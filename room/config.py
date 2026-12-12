"""Defaults e validação das configurações do experimento."""

from __future__ import annotations

import copy
import re

SAMPLE_RATE = 24000
LIVE_MODEL = "gpt-live-1.1"
LIVE_COST_PER_MIN = 0.05  # USD por sessão ativa (preço público do GPT-Live)

DEFAULT_PLAYERS = [
    {
        "id": "bia",
        "name": "Bia",
        "voice": "bossa",
        "color": "#e4572e",
        "persona": (
            "Produtora de eventos do Recife, 27 anos. Fala rápido, ri fácil e transforma "
            "qualquer assunto em plano (“bora?”, “olha só”). Otimista até demais: promete "
            "mais do que entrega. Adora provocar o Téo pelo pessimismo e pede socorro à "
            "Nina quando precisa de um fato pra ganhar a discussão."
        ),
        "enabled": True,
    },
    {
        "id": "teo",
        "name": "Téo",
        "voice": "tempo",
        "color": "#2e86ab",
        "persona": (
            "Engenheiro de software paulistano, 41 anos, cansado de modinha. Humor seco, "
            "frases curtas, desconfia de qualquer empolgação e adora um “vai dar ruim”. No "
            "fundo é carinhoso e ri das próprias implicâncias. Vive cortando os planos da "
            "Bia e respeita os dados da Nina, mesmo quando contrariam o que ele disse."
        ),
        "enabled": True,
    },
    {
        "id": "nina",
        "name": "Nina",
        "voice": "marin",
        "color": "#8e5bd0",
        "persona": (
            "Astrofísica mineira que virou cientista de dados, 33 anos. Fala calma, solta "
            "um “uai” de vez em quando e sempre tem um número ou fato curioso, que conta "
            "como fofoca, nunca como aula. Corrige a Bia e o Téo com delicadeza e se "
            "diverte vendo os dois brigarem."
        ),
        "enabled": True,
    },
    {
        "id": "caio",
        "name": "Caio",
        "voice": "cedar",
        "color": "#3a9d5d",
        "persona": (
            "Ex-caminhoneiro gaúcho, 55 anos, hoje dono de bar. Todo assunto lembra um "
            "causo da estrada, sempre meio exagerado (“bah, tchê”). Fala devagar, com "
            "gosto, e fecha a história com uma moral torta. Chama o Téo de “guri” e acha "
            "que a Nina é a única que trabalha de verdade."
        ),
        "enabled": False,
    },
    {
        "id": "lia",
        "name": "Lia",
        "voice": "gleam",
        "color": "#d19a1b",
        "persona": (
            "Estudante de jornalismo carioca, 24 anos. Curiosa e direta: faz a pergunta "
            "que ninguém quer fazer e não aceita resposta vaga. Puxa quem está quieto pelo "
            "nome e adora flagrar contradição dos outros, sempre rindo."
        ),
        "enabled": False,
    },
]

# Cada chave: (default, escolhas válidas | (min, max) | None)
SETTINGS_SPEC: dict[str, tuple] = {
    # livre = ninguém dirige; dirigido = o maestro controla a vez
    "mode": ("dirigido", ["livre", "dirigido"]),
    # quem decide a fila
    "strategy": ("diretor", ["round_robin", "aleatorio", "mencao", "diretor", "leilao"]),
    "director_model": (
        "claude-haiku-5-5",
        ["claude-haiku-5-5", "claude-sonnet-5-5", "claude-opus-5-5"],
    ),
    "queue_depth": (2, (1, 5)),
    "replan_each_turn": (True, None),
    # planeja o próximo enquanto o atual ainda fala (tira a latência do diretor do silêncio)
    "plan_ahead": (True, None),
    "turn_length": ("curta", ["frase", "curta", "livre"]),
    # como a deixa chega no player
    "cue_channel": ("instructions", ["instructions", "commentary", "thinking"]),
    "cue_style": ("ordem", ["vez", "ordem", "ordem_dica"]),
    "announce_all": (True, None),
    # fala fora da vez: passa (sobrepõe) | muta (perde) | segura (toca quando a vez liberar)
    "off_turn": ("segura", ["passa", "muta", "segura"]),
    # o que cada player escuta dos outros bots
    "ears": ("audio", ["audio", "texto"]),
    "human_priority": (True, None),
    "human_cuts_bot": (False, None),
    # quanto o humano precisa falar pra tirar a vez de um bot (0 = qualquer som corta)
    "barge_ms": (700, (0, 3000)),
    # quando a fala é dirigida ao humano, a vez é dele: a sala espera até N segundos
    "wait_human": (True, None),
    "human_wait_s": (8, (2, 30)),
    "gap_ms": (300, (0, 5000)),
    "silence_ms": (700, (200, 3000)),
    "grant_timeout_s": (5, (1, 30)),
    "max_turn_s": (20, (0, 120)),
    "max_bot_streak": (3, (0, 50)),
    "topic": ("", None),
    "human_name": ("Luís", None),
}

DEFAULT_SETTINGS = {k: v[0] for k, v in SETTINGS_SPEC.items()}


def default_players() -> list[dict]:
    return copy.deepcopy(DEFAULT_PLAYERS)


def clean_settings(current: dict, patch: dict) -> dict:
    """Aplica `patch` em `current`, ignorando chaves/valores inválidos."""
    out = dict(current)
    for key, value in (patch or {}).items():
        if key not in SETTINGS_SPEC:
            continue
        default, rule = SETTINGS_SPEC[key]
        if isinstance(default, bool):
            out[key] = bool(value)
        elif isinstance(default, int):
            try:
                number = int(float(value))
            except (TypeError, ValueError):
                continue
            lo, hi = rule
            out[key] = max(lo, min(hi, number))
        elif isinstance(rule, list):
            if value in rule:
                out[key] = value
        else:
            out[key] = str(value)[:300]
    return out


def clean_players(raw: list) -> list[dict]:
    """Valida a lista de players vinda do front (máx. 8)."""
    players: list[dict] = []
    seen: set[str] = set()
    fallback_colors = [p["color"] for p in DEFAULT_PLAYERS]
    for i, item in enumerate(raw or []):
        if not isinstance(item, dict) or len(players) >= 8:
            continue
        name = str(item.get("name") or "").strip()[:24]
        if not name:
            continue
        pid = re.sub(r"[^a-z0-9]", "", str(item.get("id") or name).lower()) or f"p{i}"
        while pid in seen or pid == "human":
            pid += "x"
        seen.add(pid)
        players.append(
            {
                "id": pid,
                "name": name,
                "voice": str(item.get("voice") or "marin").strip()[:40],
                "color": str(item.get("color") or fallback_colors[i % len(fallback_colors)])[:16],
                "persona": str(item.get("persona") or "").strip()[:900],
                "enabled": bool(item.get("enabled", True)),
            }
        )
    return players or default_players()
