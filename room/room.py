"""A sala: mixer de áudio + maestro da vez de fala.

Fluxo de áudio (tudo PCM16 mono 24 kHz, tick de 20 ms):

    mic ─┐                        ┌─► ouvido do player A  (mic + B + C ...)
         ├─► [mixer central] ─────┼─► ouvido do player B  (mic + A + C ...)
    A,B,C┘        │               └─► ...
                  └─► saída única pro navegador (A + B + C ...)

O maestro observa quem está falando (energia do áudio), monta a fila com a
estratégia escolhida e manda a deixa pro player via context append do GPT-Live.
"""

from __future__ import annotations

import asyncio
import os
import time

import numpy as np
from loguru import logger
from pipecat.audio.utils import create_stream_resampler
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    SpeechOutputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.audio.vad_processor import VADProcessor
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.workers.runner import WorkerRunner

from . import spend
from .config import LIVE_COST_PER_MIN, SAMPLE_RATE
from .director import PlanContext
from .players import LivePlayer, PlayerCallbacks, SimPlayer

TICK_SECS = 0.02
FRAME_SAMPLES = int(SAMPLE_RATE * TICK_SECS)
FRAME_BYTES = FRAME_SAMPLES * 2
SILENCE = b"\x00" * FRAME_BYTES
MAX_BACKLOG = int(SAMPLE_RATE * 2 * 1.5)  # 1,5 s de atraso acumulado → descarta
KEEP_BACKLOG = int(SAMPLE_RATE * 2 * 0.3)
SPEECH_RMS = 200.0  # energia mínima pra contar como fala
START_TICKS = 4  # 80 ms de energia → começou a falar
HOLD_MAX_AGE = 20.0  # fala guardada mais velha que isso é descartada
TEXT_SETTLE_SECS = 0.45  # espera a transcrição "assentar" depois do fim do áudio
PLAN_AHEAD_DELAY = 1.5  # quanto da fala ouvir antes de já planejar o próximo

TURN_LENGTH_TEXT = {
    "frase": "Fale uma frase só, bem curta (até uns 5 segundos), e pare.",
    "curta": "Fale uma fala curta (1 a 2 frases) e pare.",
    "livre": "Fale o quanto achar natural e pare.",
}


def _take(buf: bytearray, cap: bool = True) -> np.ndarray | None:
    n = len(buf)
    if n == 0:
        return None
    if cap and n > MAX_BACKLOG:
        del buf[: n - KEEP_BACKLOG]
    chunk = bytes(buf[:FRAME_BYTES])
    del buf[:FRAME_BYTES]
    if len(chunk) < FRAME_BYTES:
        chunk += b"\x00" * (FRAME_BYTES - len(chunk))
    return np.frombuffer(chunk, dtype=np.int16)


def _mix(parts: list[np.ndarray]) -> np.ndarray | None:
    if not parts:
        return None
    if len(parts) == 1:
        return parts[0]
    acc = np.zeros(FRAME_SAMPLES, dtype=np.int32)
    for part in parts:
        acc += part
    return np.clip(acc, -32768, 32767).astype(np.int16)


def _rms(chunk: np.ndarray) -> float:
    return float(np.sqrt(np.mean(chunk.astype(np.float32) ** 2)))


def base_instructions(cfg: dict, all_cfgs: list[dict], human_name: str) -> str:
    cast = "\n".join(
        f"- {c['name']}: {c['persona'] or 'amigo da turma'}" for c in all_cfgs if c["id"] != cfg["id"]
    )
    return (
        f"Você é {cfg['name']}. {cfg['persona'] or 'Você é descontraído e bem-humorado.'}\n\n"
        "CENA: é sexta à noite e a turma de amigos de sempre está numa chamada de voz, "
        f"jogando conversa fora. Vocês se conhecem há anos. {human_name} é o amigo humano do "
        "grupo e foi quem chamou todo mundo hoje; os outros são:\n"
        f"{cast or '- (só você e ' + human_name + ')'}\n\n"
        "COMO VOCÊ CONVERSA:\n"
        "- Português do Brasil falado, do seu jeito, com seus bordões e seu sotaque.\n"
        "- Reaja ao que ACABOU de ser dito: concorde, discorde, zoe, emende. Chame as "
        "pessoas pelo nome.\n"
        "- Tenha opinião própria e defenda. Amigo de verdade discorda e provoca; ninguém "
        "aqui é atendente nem assistente.\n"
        "- Uma ideia por fala. Nada de resumir a conversa, nada de terminar toda fala com "
        "pergunta, nada de “que legal!” vazio.\n"
        f"- Você sabe quem é cada um. Se perguntarem seu nome, é {cfg['name']}; nunca se "
        "apresente como outra pessoa nem fale por ela.\n\n"
        "BASTIDORES: um diretor invisível organiza a vez de falar por instruções (por "
        f"exemplo: “{cfg['name']}, sua vez”). Siga à risca e nunca mencione isso em voz alta. "
        "O tamanho das falas vem nas regras da sala. Notas no formato “[Sala] ...” são "
        "avisos de bastidor sobre quem falou ou de quem é a vez."
    )


class _RoomTap(FrameProcessor):
    """Ponto do pipeline principal onde a sala lê o mic e injeta o mix."""

    def __init__(self, room: "Room"):
        super().__init__(name="room-tap")
        self._room = room

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            await self._room.on_mic(frame)
            return
        if direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame, VADUserStartedSpeakingFrame):
                self._room.on_human(True)
            elif isinstance(frame, VADUserStoppedSpeakingFrame):
                self._room.on_human(False)
            elif isinstance(frame, TranscriptionFrame):
                self._room.on_human_text(frame.text)
                return
            elif isinstance(frame, InterimTranscriptionFrame):
                return
        await self.push_frame(frame, direction)
        if isinstance(frame, StartFrame):
            self._room.tap_started = True


class _Slot:
    """Estado de um player dentro da sala."""

    def __init__(self, cfg: dict, impl):
        self.cfg = cfg
        self.impl = impl
        self.id: str = cfg["id"]
        self.name: str = cfg["name"]
        self.buf = bytearray()
        self.speaking = False
        self.active_run = 0
        self.silent_run = 0
        self.spoke_at = 0.0
        self.in_turn = False  # a fala em curso começou com a vez?
        self.text = ""
        self.last_entry: dict | None = None
        self.last_final_t = 0.0
        self.warned_long = False
        self.error: str | None = None
        # fala fora da vez guardada pra tocar depois
        self.hold = bytearray()
        self.held = False
        self.hold_t = 0.0
        self.held_text = ""
        self.replaying = False
        self.interrupted = False  # cortado pelo humano: descarta o resto desta fala
        self.stats = {
            "turns": 0,
            "out_of_turn": 0,
            "skipped": 0,
            "lat_sum": 0.0,
            "lat_n": 0,
            "speak_s": 0.0,
        }

    def public(self, gated: bool) -> dict:
        s = self.stats
        return {
            **self.cfg,
            "kind": self.impl.kind,
            "ready": self.impl.ready,
            "speaking": self.speaking,
            "gated": gated,
            "holding": self.held and not self.replaying,
            "replaying": self.replaying,
            "error": self.error,
            "stats": {
                "turns": s["turns"],
                "out_of_turn": s["out_of_turn"],
                "skipped": s["skipped"],
                "latency_ms": int(s["lat_sum"] / s["lat_n"] * 1000) if s["lat_n"] else None,
                "speak_s": round(s["speak_s"], 1),
            },
        }


class Room:
    def __init__(self, hub, transport, sim: bool, kind: str = "webrtc", room_name: str = ""):
        """`transport` é qualquer transporte Pipecat com áudio de entrada e saída.

        kind="webrtc": um navegador ligado direto no servidor (SmallWebRTC).
        kind="livekit": o servidor entra como participante numa sala LiveKit; todos os
        humanos da sala chegam mixados numa entrada só e ouvem a mesma trilha de saída.
        """
        self.hub = hub
        self.sim = sim
        self.kind = kind
        self.room_name = room_name
        self.humans: list[str] = []
        self.running = False
        self.tap_started = False
        self.started_at = time.time()

        # estado do maestro
        self.floor: str | None = None  # id do player | "human" | None
        self.queue: list[dict] = []
        self.epoch = 0
        self.bot_streak = 0
        self.last_speaker: str | None = None
        self.granted_at = 0.0
        self.grant_started = False
        self.planning = False
        self.human_speaking = False
        self.overlap_s = 0.0
        self.director_stats = {"n": 0, "lat_sum": 0.0, "errors": 0}
        self._grant_timer: asyncio.Task | None = None
        self._preplan: asyncio.Task | None = None  # plano feito durante a fala em curso
        self._preplan_for: str | None = None
        self.queue_sticky = False  # fila é uma sequência pedida: não replanejar no meio
        self._director_base = hub.director.spent_usd
        self.human_misses = 0  # vezes seguidas que o humano teve a vez e não falou
        self._human_took = False
        self._barge_pending = False
        self._barge_task: asyncio.Task | None = None
        self._floor_idle = 0
        self._human_text_event = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._ticks = 0
        self._dirty = True
        self._entry_seq = 0

        self.mic_buf = bytearray()
        self._mic_resampler = create_stream_resampler()

        settings = hub.settings
        cfgs = [c for c in hub.players_cfg if c["enabled"]]
        callbacks = PlayerCallbacks(
            on_audio=self._on_player_audio,
            on_text=self._on_player_text,
            on_ready=self._on_player_ready,
            on_error=self._on_player_error,
        )
        self.slots: dict[str, _Slot] = {}
        for index, cfg in enumerate(cfgs):
            if sim:
                impl = SimPlayer(cfg, index, callbacks)
            else:
                impl = LivePlayer(
                    cfg, base_instructions(cfg, cfgs, settings["human_name"]), callbacks
                )
            self.slots[cfg["id"]] = _Slot(cfg, impl)

        # pipeline principal: transporte ⇄ sala
        self.transport = transport
        vad = VADProcessor(
            vad_analyzer=SileroVADAnalyzer(
                params=VADParams(stop_secs=max(0.3, settings["silence_ms"] / 1000))
            )
        )
        self.tap = _RoomTap(self)
        processors: list = [self.transport.input(), vad]
        self.has_stt = bool(os.getenv("OPENAI_API_KEY"))
        if self.has_stt:
            from pipecat.services.openai.stt import OpenAIRealtimeSTTService
            from pipecat.transcriptions.language import Language

            processors.append(
                OpenAIRealtimeSTTService(
                    api_key=os.environ["OPENAI_API_KEY"],
                    should_interrupt=False,
                    settings=OpenAIRealtimeSTTService.Settings(
                        language=Language.PT, noise_reduction="near_field"
                    ),
                )
            )
        processors += [self.tap, self.transport.output()]
        self.main_worker = PipelineWorker(
            Pipeline(processors),
            name="sala",
            idle_timeout_secs=None,
            enable_rtvi=False,
            params=PipelineParams(audio_in_sample_rate=16000, audio_out_sample_rate=SAMPLE_RATE),
        )
        self.runner = WorkerRunner(handle_sigint=False)

        if kind == "livekit":

            @self.transport.event_handler("on_participant_connected")
            async def _on_participant_connected(_transport, participant_id):
                if participant_id not in self.humans:
                    self.humans.append(participant_id)
                self.log("sistema", f"{participant_id} entrou pela LiveKit.")
                self._dirty = True

            @self.transport.event_handler("on_participant_disconnected")
            async def _on_participant_disconnected(_transport, participant_id):
                if participant_id in self.humans:
                    self.humans.remove(participant_id)
                self.log("sistema", f"{participant_id} saiu.")
                self._dirty = True
                if not self.humans:
                    await self.stop()  # sem humanos, não deixa sessões pagas abertas

        else:

            @self.transport.event_handler("on_client_disconnected")
            async def _on_client_disconnected(_transport, _client):
                await self.stop()

    # ------------------------------------------------------------------ ciclo de vida

    async def run(self) -> None:
        self.running = True
        workers = [self.main_worker] + [
            s.impl.worker for s in self.slots.values() if s.impl.worker is not None
        ]
        await self.runner.add_workers(*workers)
        for slot in self.slots.values():
            await slot.impl.start()
        self._spawn(self._audio_loop())
        self._spawn(self._state_loop())
        if self.kind == "livekit":
            self._spawn(self._empty_room_guard())
        mode = "simulada" if self.sim else "GPT-Live"
        self.log("sistema", f"Sala aberta ({mode}, {self.kind}) com {len(self.slots)} players.")
        try:
            await self.runner.run()
        except Exception as e:
            logger.exception("sala caiu")
            self.log("erro", f"Sala caiu: {e}")
        finally:
            self.running = False
            for task in list(self._tasks):
                task.cancel()
            for slot in self.slots.values():
                await slot.impl.stop()
            minutes = (time.time() - self.started_at) / 60
            self.save_spend(ended=True)
            cost = self.spend_record()["total_usd"]
            self.log("sistema", f"Sala encerrada após {minutes:.1f} min — US$ {cost:.2f}.")
            self.hub.emit({"type": "spend", "spend": spend.summary()})
            if self.hub.room is self:
                self.hub.room = None
            await self.hub.broadcast({"type": "room", "room": None})

    async def _empty_room_guard(self) -> None:
        """Fecha a sala LiveKit se nenhum humano aparecer."""
        await asyncio.sleep(45)
        if self.running and not self.humans:
            self.log("sistema", "Ninguém entrou na sala LiveKit em 45s — encerrando.")
            await self.stop()

    async def stop(self) -> None:
        if self.running:
            self.running = False
            await self.runner.cancel()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._task_done)
        return task

    def _task_done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.opt(exception=task.exception()).error("tarefa da sala falhou")

    # ------------------------------------------------------------------ áudio

    async def on_mic(self, frame: InputAudioRawFrame) -> None:
        audio = frame.audio
        if frame.sample_rate != SAMPLE_RATE:
            audio = await self._mic_resampler.resample(audio, frame.sample_rate, SAMPLE_RATE)
        if audio:
            self.mic_buf.extend(audio)

    def _on_player_audio(self, pid: str, audio: bytes) -> None:
        slot = self.slots.get(pid)
        if slot:
            slot.buf.extend(audio)

    async def _audio_loop(self) -> None:
        loop = asyncio.get_running_loop()
        next_t = loop.time()
        while self.running:
            next_t += TICK_SECS
            delay = next_t - loop.time()
            if delay < -0.25:  # ficou pra trás: recomeça o relógio em vez de correr atrás
                next_t = loop.time()
            elif delay > 0:
                await asyncio.sleep(delay)
            await self._tick()

    def _gated(self, slot: _Slot) -> bool:
        s = self.hub.settings
        if s["mode"] != "dirigido":
            return False
        if s["human_cuts_bot"] and self.human_speaking:
            return True
        return s["off_turn"] != "passa" and self.floor != slot.id

    async def _tick(self) -> None:
        settings = self.hub.settings
        mic = _take(self.mic_buf)
        audible: dict[str, np.ndarray] = {}
        hold_mode = settings["mode"] == "dirigido" and settings["off_turn"] == "segura"
        loud = 0
        for slot in self.slots.values():
            chunk = _take(slot.buf)
            level = _rms(chunk) if chunk is not None else 0.0
            self._track_speaking(slot, level)
            voiced = chunk is not None and (slot.speaking or level > SPEECH_RMS)
            out = None
            if slot.interrupted:
                pass  # fala cortada pelo humano: nem toca nem guarda
            elif slot.replaying:
                # tocando a fala guardada; o que ele disser agora entra no fim da fita
                if voiced:
                    slot.hold.extend(chunk.tobytes())
                out = _take(slot.hold, cap=False)
                if out is None and not slot.speaking:
                    self._end_replay(slot)
            elif chunk is not None and level > 1.0:
                if not self._gated(slot):
                    out = chunk
                elif hold_mode and voiced:
                    if not slot.held:
                        slot.held = True
                        slot.hold_t = time.time()
                        self._dirty = True
                    slot.hold.extend(chunk.tobytes())
            if out is not None:
                audible[slot.id] = out
                loud += _rms(out) > SPEECH_RMS
        if loud + self.human_speaking > 1:
            self.overlap_s += TICK_SECS
        if hold_mode and self.floor is None and not self.human_speaking:
            self._try_release()

        if audible and self.tap_started:
            out = _mix(list(audible.values()))
            await self.tap.push_frame(
                SpeechOutputAudioRawFrame(
                    audio=out.tobytes(), sample_rate=SAMPLE_RATE, num_channels=1
                )
            )

        hear_bots = settings["ears"] == "audio"
        for slot in self.slots.values():
            if slot.impl.kind != "live" or not slot.impl.ready:
                continue
            parts = [mic] if mic is not None else []
            if hear_bots:
                parts += [c for pid, c in audible.items() if pid != slot.id]
            ear = _mix(parts)
            await slot.impl.feed(ear.tobytes() if ear is not None else SILENCE)

        self._ticks += 1
        if self._ticks % 25 == 0:
            self._watchdog()

    def _track_speaking(self, slot: _Slot, level: float) -> None:
        if level > SPEECH_RMS:
            slot.active_run += 1
            slot.silent_run = 0
        else:
            slot.silent_run += 1
            if slot.silent_run > 5:
                slot.active_run = 0
        if not slot.speaking and slot.active_run >= START_TICKS:
            slot.speaking = True
            self._on_player_start(slot)
        elif slot.speaking and slot.silent_run * 20 >= self.hub.settings["silence_ms"]:
            slot.speaking = False
            self._on_player_stop(slot)

    def _watchdog(self) -> None:
        settings = self.hub.settings
        if settings["mode"] != "dirigido":
            return
        slot = self.slots.get(self.floor or "")
        # rede de segurança: vez presa num bot que já terminou → libera e segue
        idle = slot and self.grant_started and not slot.speaking and not slot.replaying
        self._floor_idle = self._floor_idle + 1 if idle else 0
        if self._floor_idle >= 8:  # ~4 s
            self._floor_idle = 0
            self.log("maestro", f"Vez presa em {slot.name} — liberando.")
            self._drop_hold(slot, "vez presa")
            self.last_speaker = slot.id
            self.floor = None
            self._spawn(self.advance("vez presa"))
            return
        limit = settings["max_turn_s"]
        if not limit:
            return
        if slot and slot.speaking and not slot.warned_long:
            if time.time() - slot.spoke_at > limit:
                slot.warned_long = True
                self.log("maestro", f"{slot.name} passou de {limit}s — pedindo pra concluir.")
                self._spawn(
                    slot.impl.append(
                        "instructions", "Conclua sua fala agora, em poucas palavras, e pare."
                    )
                )

    # ------------------------------------------------------------------ eventos dos players

    async def _on_player_ready(self, pid: str) -> None:
        slot = self.slots[pid]
        self.log("sistema", f"{slot.name} entrou na sala.")
        await slot.impl.append("instructions", self._rules_text())
        self._dirty = True

    def _on_player_error(self, pid: str, error: str) -> None:
        slot = self.slots.get(pid)
        if slot:
            slot.error = error[:300]
            self.log("erro", f"{slot.name}: {error[:300]}")

    def _on_player_start(self, slot: _Slot) -> None:
        now = time.time()
        slot.spoke_at = now
        slot.warned_long = False
        self._dirty = True
        if self.hub.settings["mode"] != "dirigido":
            slot.in_turn = True
            self.floor = slot.id
            return
        if self.floor == slot.id:
            slot.in_turn = True
            if not self.grant_started:
                self.grant_started = True
                self._cancel_grant_timer()
                latency = now - self.granted_at
                slot.stats["lat_sum"] += latency
                slot.stats["lat_n"] += 1
                self.log("vez", f"{slot.name} começou a falar {int(latency * 1000)} ms após a deixa.")
                self._start_preplan(slot)
        else:
            slot.in_turn = False
            slot.stats["out_of_turn"] += 1
            holder = self._name(self.floor) or "ninguém"
            how = ""
            if self._gated(slot):
                hold = self.hub.settings["off_turn"] == "segura"
                how = " (guardada pra tocar depois)" if hold else " (mutada)"
            self.log("fora", f"{slot.name} falou fora da vez{how} — a vez era de {holder}.")

    def _on_player_stop(self, slot: _Slot) -> None:
        slot.interrupted = False
        slot.stats["speak_s"] += max(0.0, time.time() - slot.spoke_at)
        self._dirty = True
        self._spawn(self._after_player_stop(slot))

    async def _after_player_stop(self, slot: _Slot) -> None:
        await asyncio.sleep(TEXT_SETTLE_SECS)
        if slot.speaking:  # era só uma pausa: a fala continuou
            return
        if slot.held:  # fala guardada: o texto só entra na conversa quando ela tocar
            slot.held_text += slot.text
            slot.text = ""
            self.hub.emit({"type": "partial", "speaker": slot.id, "text": ""})
            return
        slot.stats["turns"] += 1
        await self._finalize_text(slot)
        settings = self.hub.settings
        if settings["mode"] != "dirigido":
            self.last_speaker = slot.id
            if self.floor == slot.id:
                self.floor = None
        elif self.floor == slot.id and self.grant_started:
            self.bot_streak += 1
            self.last_speaker = slot.id
            self.floor = None
            await self.advance(f"fim da fala de {slot.name}", waited=TEXT_SETTLE_SECS)
        self._dirty = True

    def _on_player_text(self, pid: str, text: str) -> None:
        slot = self.slots.get(pid)
        if not slot or not text:
            return
        slot.text += text
        recent = slot.last_entry and time.time() - slot.last_final_t < 2.0
        if not slot.speaking and recent:
            # transcrição atrasada de uma fala já fechada: emenda na mesma entrada
            slot.last_entry["text"] = (slot.last_entry["text"] + slot.text).strip()
            slot.text = ""
            self.hub.emit({"type": "entry_update", "entry": slot.last_entry})
        else:
            self.hub.emit({"type": "partial", "speaker": pid, "text": slot.text.strip()})

    # ---- fala fora da vez guardada e tocada depois ----

    def _drop_hold(self, slot: _Slot, why: str) -> None:
        if slot.held or slot.replaying:
            self.log("fora", f"Fala guardada de {slot.name} descartada ({why}).")
        slot.hold.clear()
        slot.held = slot.replaying = False
        slot.held_text = ""

    def _try_release(self) -> bool:
        """Vez livre: toca a fala guardada mais antiga, se houver."""
        if self.floor is not None or self.human_speaking:
            return False
        # Fala guardada é resposta a algo que já foi dito: toca mesmo depois do limite de
        # bots seguidos (o limite só impede o diretor de escalar mais gente). O teto abaixo
        # evita bots se auto-escalando sem parar.
        limit = self.hub.settings["max_bot_streak"]
        if limit and self.bot_streak >= limit + len(self.slots):
            return False
        now = time.time()
        waiting = sorted((s for s in self.slots.values() if s.held), key=lambda s: s.hold_t)
        for slot in waiting:
            if now - slot.hold_t > HOLD_MAX_AGE:
                self._drop_hold(slot, "ficou velha")
                continue
            if not slot.speaking and len(slot.hold) < SAMPLE_RATE * 2 * 1.8:
                # "uhum", "tá", risadinha: reação de fundo não merece um turno
                self._drop_hold(slot, "era só uma reação curta")
                continue
            self.epoch += 1  # cancela plano/deixa em andamento: esta fala entra antes
            self._cancel_grant_timer()
            # já está falando: sai da fila pra não falar duas vezes
            self.queue = [q for q in self.queue if q["id"] != slot.id]
            self.floor = slot.id
            self.grant_started = True
            slot.replaying = True
            slot.in_turn = True
            self._start_preplan(slot)  # já planeja o próximo enquanto a fala guardada toca
            delay = now - slot.hold_t
            self.log("vez", f"Tocando a fala de {slot.name} (esperou {delay:.1f}s pela vez).")
            self._dirty = True
            return True
        return False

    def _end_replay(self, slot: _Slot) -> None:
        slot.replaying = False
        self._spawn(self._finish_replay(slot))

    async def _finish_replay(self, slot: _Slot) -> None:
        await asyncio.sleep(TEXT_SETTLE_SECS + 0.1)
        slot.held = False
        slot.text = slot.held_text + slot.text
        slot.held_text = ""
        slot.stats["turns"] += 1
        await self._finalize_text(slot, flags=["esperou a vez"])
        if self.floor == slot.id:
            self.bot_streak += 1
            self.last_speaker = slot.id
            self.floor = None
            await self.advance(f"fim da fala guardada de {slot.name}", waited=TEXT_SETTLE_SECS)
        self._dirty = True

    async def _finalize_text(self, slot: _Slot, flags: list[str] | None = None) -> None:
        text, slot.text = slot.text.strip(), ""
        self.hub.emit({"type": "partial", "speaker": slot.id, "text": ""})
        if not text:
            return
        if flags is None:
            flags = [] if slot.in_turn else ["fora da vez"]
        slot.last_entry = self._add_entry(slot.id, text, flags)
        slot.last_final_t = time.time()
        # os outros precisam saber quem falou (e, no modo texto, o que foi dito)
        if self.hub.settings["ears"] == "texto":
            note = f"[Sala] {slot.name} disse: {text}"
        else:
            note = f"[Sala] Quem acabou de falar foi {slot.name}."
        for other in self.slots.values():
            if other.id != slot.id and other.impl.kind == "live":
                await other.impl.append("thinking", note)

    # ------------------------------------------------------------------ humano

    def on_human(self, speaking: bool) -> None:
        settings = self.hub.settings
        self._dirty = True
        directed = settings["mode"] == "dirigido"
        if speaking:
            self.human_speaking = True
            self.human_misses = 0
            self._human_text_event.clear()
            self._human_took = False
            self._barge_pending = False
            if self.floor == "human":
                self._cancel_grant_timer()  # ele começou a responder: para o relógio
            if directed:
                holder = self.slots.get(self.floor or "")
                bot_talking = holder is not None and (holder.speaking or holder.replaying)
                if not bot_talking:
                    # vez livre, diretor decidindo ou bot que nem começou: a vez é do humano.
                    # (Isso vale mesmo sem "prioridade": prioridade é só o direito de CORTAR.)
                    self._human_takes_floor()
                elif settings["human_priority"]:
                    if settings["barge_ms"] > 0:
                        # só corta se a fala se sustentar (risada, "aham" e eco não derrubam)
                        self._barge_pending = True
                        self._barge_task = self._spawn(
                            self._barge_after(settings["barge_ms"] / 1000)
                        )
                    else:
                        self._human_takes_floor()
                # sem prioridade e com bot falando: o bot termina, mas a sala não segue
                # enquanto o humano estiver falando (ver advance) e o diretor lê o que ele disse
        else:
            self.human_speaking = False
            if self._barge_task and not self._barge_task.done():
                self._barge_task.cancel()
            self._barge_task = None
            if directed and self._barge_pending and not self._human_took:
                self.log(
                    "vez",
                    f"{settings['human_name']} fez um som curto — {self._name(self.floor) or 'a sala'} "
                    "segue com a vez.",
                )
                return
            self._spawn(self._after_human_stop())

    async def _barge_after(self, delay: float) -> None:
        await asyncio.sleep(delay)
        if self.human_speaking and not self._human_took:
            self._human_takes_floor()

    def _human_takes_floor(self) -> None:
        settings = self.hub.settings
        self._human_took = True
        self.epoch += 1
        self.queue.clear()
        self.queue_sticky = False
        self._cancel_grant_timer()
        for held_slot in self.slots.values():  # o humano falou: o que esperava caducou
            if held_slot.held or held_slot.replaying:
                self._drop_hold(held_slot, f"{settings['human_name']} falou")
        if self._preplan:
            self._preplan.cancel()
            self._preplan = None
        holder = self.slots.get(self.floor or "")
        if holder:
            # O resto dessa fala é descartado (não guardado): tocar o fim de uma fala
            # interrompida 20 s depois sai fora de contexto.
            holder.interrupted = holder.speaking
            self._spawn(
                holder.impl.append(
                    "instructions",
                    f"Cancelado: {settings['human_name']} começou a falar. Pare, fique "
                    "em silêncio e escute; espere uma nova deixa.",
                )
            )
            self.log("vez", f"{settings['human_name']} tomou a vez de {holder.name}.")
        self.floor = "human"
        self._dirty = True

    def on_human_text(self, text: str) -> None:
        text = (text or "").strip()
        if text:
            self._add_entry("human", text)
            self._human_text_event.set()

    async def _after_human_stop(self) -> None:
        if self.has_stt:
            try:
                await asyncio.wait_for(self._human_text_event.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                pass
        else:
            self._add_entry("human", "(fala do humano — sem transcrição)")
        if self.human_speaking or not self.running:
            return
        self.bot_streak = 0
        self.last_speaker = "human"
        if self.hub.settings["mode"] == "dirigido":
            if self.floor == "human":
                self.floor = None
            if self.floor is None:
                await self.advance(f"fim da fala de {self.hub.settings['human_name']}")
        self._dirty = True

    # ------------------------------------------------------------------ maestro

    def _name(self, who: str | None) -> str | None:
        if who == "human":
            return self.hub.settings["human_name"]
        slot = self.slots.get(who or "")
        return slot.name if slot else None

    def _eligible(self) -> list[_Slot]:
        return [s for s in self.slots.values() if s.impl.ready]

    def _rules_text(self) -> str:
        settings = self.hub.settings
        if settings["mode"] == "dirigido":
            rules = (
                "REGRA DA SALA (modo dirigido): só fale quando o diretor avisar que é a sua vez. "
                "Fora da sua vez fique em silêncio total, mesmo que falem com você — apenas "
                "escute, sem “uhum” nem comentários. Quando for a sua vez: "
                + TURN_LENGTH_TEXT[settings["turn_length"]]
            )
        else:
            rules = (
                "REGRA DA SALA (modo livre): não há fila. Fale quando achar natural, sem "
                "atropelar quem estiver falando. " + TURN_LENGTH_TEXT[settings["turn_length"]]
            )
        if settings["topic"]:
            rules += f" Tema da conversa: {settings['topic']}."
        return rules

    def _cancel_grant_timer(self) -> None:
        if self._grant_timer and not self._grant_timer.done():
            self._grant_timer.cancel()
        self._grant_timer = None

    async def advance(self, reason: str, waited: float = 0.0, skip_human: bool = False) -> None:
        """Decide (se preciso) e entrega a vez pro próximo da fila."""
        settings = self.hub.settings
        if settings["mode"] != "dirigido" or not self.running:
            return
        if settings["off_turn"] == "segura" and self._try_release():
            return  # tinha fala guardada esperando: ela entra antes de planejar
        self.epoch += 1
        mine = self.epoch
        if self.human_speaking:
            return  # nunca entrega a vez por cima do humano; segue quando ele terminar
        if self.human_misses >= 2:
            # demos a vez ao humano duas vezes e ele não falou: aí sim a sala espera
            self.floor = None
            self.queue.clear()
            self.log("maestro", f"{settings['human_name']} parece ausente — sala em espera.")
            self._dirty = True
            return
        limit = settings["max_bot_streak"]
        in_sequence = self.queue_sticky and bool(self.queue)  # ex.: todos se apresentando
        # Limite de bots seguidos não trava a conversa: é hora de reavaliar pelo contexto.
        pressure = bool(limit) and self.bot_streak >= limit and not in_sequence
        if pressure and settings["strategy"] != "diretor":
            # sem LLM pra julgar o contexto: a vez vai pro humano (com tempo de espera)
            self.queue.clear()
            self.log("maestro", f"{self.bot_streak} bots seguidos — vez de {settings['human_name']}.")
            await self._grant_human()
            return

        gap = settings["gap_ms"] / 1000 - waited
        if gap > 0:
            await asyncio.sleep(gap)
            if mine != self.epoch:
                return

        ids = {s.id for s in self._eligible()}
        if settings["wait_human"] and not skip_human and self.last_speaker != "human":
            ids.add("human")
        self.queue = [q for q in self.queue if q["id"] in ids]
        if not self.queue:
            self.queue_sticky = False
        if pressure or not self.queue or (settings["replan_each_turn"] and not self.queue_sticky):
            self.planning = True
            self._dirty = True
            preplan, self._preplan = self._preplan, None
            ahead = not pressure and preplan is not None and self._preplan_for == self.last_speaker
            if ahead:
                plan = await preplan  # já estava rodando enquanto o player falava
                plan.method += " (antecipado)"
            else:
                if preplan:
                    preplan.cancel()
                plan = await self._make_plan(
                    allow_human=not skip_human, streak=self.bot_streak if pressure else 0
                )
            plan.queue = [q for q in plan.queue if q["id"] in ids]
            if pressure:
                plan.method += f" (reavaliação após {self.bot_streak} bots)"
                plan.queue = plan.queue[:1]
                for q in plan.queue:
                    q["force_hint"] = True  # a dica é o que traz o humano de volta
            self.planning = False
            self._dirty = True
            if mine != self.epoch:
                self.log("maestro", f"Plano descartado ({plan.latency_ms} ms): a sala mudou.")
                return
            self.queue = plan.queue
            self.queue_sticky = bool(plan.extra.get("sticky"))
            order = " → ".join(self._name(q["id"]) or q["id"] for q in plan.queue)
            self.log(
                "plano",
                f"[{plan.method}] {order or '(vazio)'}"
                + (f" — {plan.reason}" if plan.reason else ""),
                latency_ms=plan.latency_ms,
                trigger=reason,
            )

        if not self.queue:
            self.floor = None
            self.log("maestro", f"Fila vazia — aguardando {settings['human_name']}.")
            self._dirty = True
            return
        item = self.queue.pop(0)
        if item["id"] == "human":
            await self._grant_human()
        else:
            await self.grant(item)

    async def _grant_human(self) -> None:
        """A fala foi dirigida ao humano: a vez é dele e os bots esperam."""
        settings = self.hub.settings
        name = settings["human_name"]
        wait = settings["human_wait_s"]
        self._cancel_grant_timer()
        self.floor = "human"
        self.log("vez", f"Vez de {name} — a sala espera até {wait}s.")
        if settings["announce_all"]:
            for slot in self.slots.values():
                note = (
                    f"[Sala] {slot.name}, a vez agora é de {name} (o humano). Você só escuta, "
                    "em silêncio; não responda no lugar dele."
                )
                await slot.impl.append("thinking", note)
        self._dirty = True
        self._grant_timer = self._spawn(self._human_wait_timeout(self.epoch, wait))

    async def _human_wait_timeout(self, epoch: int, wait: int) -> None:
        await asyncio.sleep(wait)
        if epoch == self.epoch and self.floor == "human" and not self.human_speaking:
            self.log("vez", f"{self.hub.settings['human_name']} não respondeu em {wait}s — seguindo.")
            self.human_misses += 1
            self.bot_streak = 0  # ele passou a vez: os bots ganham mais uma rodada
            self.floor = None
            self._grant_timer = None
            await self.advance("humano não respondeu", skip_human=True)

    async def _make_plan(
        self, speaking: _Slot | None = None, allow_human: bool = True, streak: int = 0
    ):
        """Chama a estratégia de fila. Com `speaking`, planeja no meio da fala dele."""
        settings = self.hub.settings
        transcript = [
            {"speaker": e["speaker"], "name": e["name"], "text": e["text"]}
            for e in self.hub.entries[-14:]
        ]
        last_speaker = self.last_speaker
        if speaking:
            partial = (speaking.text.strip() + " …") if speaking.text.strip() else "(falando agora)"
            transcript.append({"speaker": speaking.id, "name": speaking.name, "text": partial})
            last_speaker = speaking.id
        ctx = PlanContext(
            allow_human=allow_human and bool(settings["wait_human"]) and last_speaker != "human",
            streak=streak,
            spoken={s.id: s.stats["turns"] for s in self.slots.values()},
            recent_bots=[e["name"] for e in self.hub.entries if e["speaker"] != "human"][-3:]
            + ([speaking.name] if speaking else []),
            players=[
                {"id": s.id, "name": s.name, "persona": s.cfg["persona"]}
                for s in self._eligible()
            ],
            transcript=transcript,
            last_speaker=last_speaker,
            human_name=settings["human_name"],
            topic=settings["topic"],
            depth=settings["queue_depth"],
            model=settings["director_model"],
        )
        plan = await self.hub.director.plan(settings["strategy"], ctx)
        self.director_stats["n"] += 1
        self.director_stats["lat_sum"] += plan.latency_ms
        if plan.error:
            self.director_stats["errors"] += 1
            self.log("erro", f"Diretor falhou ({plan.error}) — usando rodízio.")
        return plan

    async def _plan_ahead(self, slot: _Slot) -> object:
        await asyncio.sleep(PLAN_AHEAD_DELAY)
        return await self._make_plan(speaking=slot)

    def _start_preplan(self, slot: _Slot) -> None:
        settings = self.hub.settings
        if not settings["plan_ahead"] or not (settings["replan_each_turn"] or not self.queue):
            return
        if self.queue and self.queue_sticky:
            return
        if self._preplan and not self._preplan.done():
            self._preplan.cancel()
        self._preplan = asyncio.create_task(self._plan_ahead(slot))
        self._preplan_for = slot.id

    def _cue_text(self, slot: _Slot, hint: str, force_hint: bool = False) -> str:
        settings = self.hub.settings
        style = settings["cue_style"]
        prev = self._name(self.last_speaker)
        nxt = self._name(self.queue[0]["id"]) if self.queue else None
        parts: list[str] = []
        # o nome vai na deixa: reforça quem ela é a cada turno
        if style == "vez" or not prev:
            parts.append(f"{slot.name}, sua vez de falar agora.")
        else:
            parts.append(f"{slot.name}, sua vez: você fala agora, logo depois de {prev}.")
        if style != "vez" and nxt:
            parts.append(f"Depois de você quem fala é {nxt}.")
        if (style == "ordem_dica" or force_hint) and hint:
            parts.append(
                f"Sugestão do diretor (ignore se não combinar com o que você acabou de ouvir): {hint}"
            )
        parts.append(TURN_LENGTH_TEXT[settings["turn_length"]])
        return " ".join(parts)

    async def grant(self, item: dict) -> None:
        slot = self.slots.get(item["id"])
        if not slot or not slot.impl.ready:
            return
        settings = self.hub.settings
        self._cancel_grant_timer()
        if slot.held and not slot.replaying:
            # ele já falou (fora da vez) e a fala está guardada: a vez dele É tocar essa fala.
            # Sem isso a fala ficava presa e a sala travava com a vez nele.
            self.floor = slot.id
            self.grant_started = True
            slot.replaying = True
            slot.in_turn = True
            waited = time.time() - slot.hold_t
            self.log("vez", f"Vez de {slot.name}: tocando o que já tinha falado ({waited:.1f}s atrás).")
            self._dirty = True
            return
        self.floor = slot.id
        self.granted_at = time.time()
        self.grant_started = slot.speaking  # já estava falando? então a vez "pegou" na hora
        if self.grant_started:
            self._start_preplan(slot)
        slot.in_turn = True
        cue = self._cue_text(slot, item.get("hint", ""), bool(item.get("force_hint")))
        self.log("deixa", f"→ {slot.name} [{settings['cue_channel']}]: {cue}")
        await slot.impl.append(settings["cue_channel"], cue, cue=True)
        if settings["announce_all"]:
            # Vai como contexto silencioso (thinking) e endereçado pelo nome: como instrução,
            # "agora quem fala é Bia" fazia outro player responder "eu sou a Bia".
            line = " → ".join(self._name(q["id"]) or "?" for q in self.queue)
            for other in self.slots.values():
                if other.id != slot.id:
                    note = (
                        f"[Sala] {other.name}, a vez agora é de outra pessoa ({slot.name}). "
                        f"Você continua sendo {other.name} e só escuta, em silêncio, até "
                        "receber a sua deixa."
                    ) + (f" Próximos da fila: {line}." if line else "")
                    await other.impl.append("thinking", note)
        self._dirty = True
        if not self.grant_started:
            self._grant_timer = self._spawn(self._grant_timeout(slot, self.epoch))

    async def _grant_timeout(self, slot: _Slot, epoch: int) -> None:
        await asyncio.sleep(self.hub.settings["grant_timeout_s"])
        if epoch == self.epoch and self.floor == slot.id and not self.grant_started:
            slot.stats["skipped"] += 1
            self.log("vez", f"{slot.name} não falou em {self.hub.settings['grant_timeout_s']}s — passando a vez.")
            self.floor = None
            self._grant_timer = None
            await self.advance(f"{slot.name} não falou")

    # ------------------------------------------------------------------ comandos do front

    async def on_settings_changed(self, old: dict, new: dict) -> None:
        if any(old[k] != new[k] for k in ("mode", "topic", "turn_length")):
            if old["mode"] != new["mode"]:
                self.epoch += 1
                self.queue.clear()
                self.floor = None
                self._cancel_grant_timer()
                self.log("maestro", f"Modo da sala: {new['mode']}.")
            rules = self._rules_text()
            for slot in self.slots.values():
                await slot.impl.append("instructions", rules)
        self._dirty = True

    async def action(self, name: str, data: dict) -> None:
        if name in ("next", "give", "kickoff"):
            self.human_misses = 0
        if name == "next":
            self.floor = None
            await self.advance("manual")
        elif name == "give":
            if data.get("id") in self.slots:
                self.epoch += 1
                await self.grant({"id": data["id"], "hint": ""})
        elif name == "kickoff":
            self.bot_streak = 0
            self.floor = None
            await self.advance("largada")
        elif name == "stop":
            await self.stop()

    # ------------------------------------------------------------------ estado pro front

    def _add_entry(self, speaker: str, text: str, flags: list[str] | None = None) -> dict:
        self._entry_seq += 1
        entry = {
            "id": f"{int(self.started_at)}-{self._entry_seq}",
            "speaker": speaker,
            "name": self._name(speaker) or speaker,
            "text": text,
            "flags": flags or [],
            "t": time.time(),
        }
        self.hub.add_entry(entry)
        return entry

    def log(self, kind: str, text: str, **data) -> None:
        self.hub.add_log({"kind": kind, "text": text, "t": time.time(), **data})

    def spend_record(self, ended: bool = False) -> dict:
        live = sum(1 for s in self.slots.values() if s.impl.kind == "live")
        minutes = (time.time() - self.started_at) / 60
        live_usd = minutes * live * LIVE_COST_PER_MIN
        director_usd = self.hub.director.spent_usd - self._director_base
        return {
            "id": f"{int(self.started_at)}",
            "started_at": self.started_at,
            "ended": ended,
            "minutes": round(minutes, 2),
            "transport": self.kind,
            "sim": self.sim,
            "players": live,
            "live_usd": round(live_usd, 4),
            "director_usd": round(director_usd, 4),
            "director_calls": self.director_stats["n"],
            "total_usd": round(live_usd + director_usd, 4),
            "strategy": self.hub.settings["strategy"],
        }

    def save_spend(self, ended: bool = False) -> None:
        if self.sim:
            return  # simulação não gasta
        try:
            spend.upsert(self.spend_record(ended))
        except OSError as e:
            logger.warning(f"não consegui gravar o histórico de gastos: {e}")

    def public(self) -> dict:
        live = sum(1 for s in self.slots.values() if s.impl.kind == "live")
        minutes = (time.time() - self.started_at) / 60
        d = self.director_stats
        return {
            "sim": self.sim,
            "kind": self.kind,
            "room_name": self.room_name,
            "humans": self.humans,
            "started_at": self.started_at,
            "floor": self.floor,
            "queue": self.queue,
            "planning": self.planning,
            "bot_streak": self.bot_streak,
            "human_speaking": self.human_speaking,
            "players": [s.public(self._gated(s)) for s in self.slots.values()],
            "metrics": {
                "overlap_s": round(self.overlap_s, 1),
                "director_calls": d["n"],
                "director_ms": int(d["lat_sum"] / d["n"]) if d["n"] else None,
                "director_errors": d["errors"],
                "cost_usd": round(
                    minutes * live * LIVE_COST_PER_MIN
                    + self.hub.director.spent_usd
                    - self._director_base,
                    3,
                ),
            },
        }

    async def _state_loop(self) -> None:
        last_forced = 0.0
        last_saved = time.time()
        while self.running:
            await asyncio.sleep(0.1)
            now = time.time()
            if now - last_saved > 5.0:  # checkpoint: derrubar o servidor não perde a conta
                last_saved = now
                self.save_spend()
                if not self.sim:
                    self.hub.emit({"type": "spend", "spend": spend.summary()})
            if self._dirty or now - last_forced > 2.0:
                self._dirty = False
                last_forced = now
                await self.hub.broadcast({"type": "room", "room": self.public()})
