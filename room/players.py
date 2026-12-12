"""Players: sessão GPT-Live real (via Pipecat) ou simulada (bipes, sem API)."""

from __future__ import annotations

import asyncio
import math
import os
import random
from typing import Awaitable, Callable

import numpy as np
from loguru import logger
from pipecat.frames.frames import (
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    LLMContextFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    SpeechOutputAudioRawFrame,
    StartFrame,
    TranscriptionFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
    TTSTextFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.services.openai.live import events as live_events
from pipecat.services.openai.live.llm import OpenAILiveLLMService

from .config import LIVE_MODEL, SAMPLE_RATE

_CHANNEL_EVENTS = {
    "instructions": live_events.SessionInstructionsAppendEvent,
    "commentary": live_events.SessionCommentaryAppendEvent,
    "thinking": live_events.SessionThinkingAppendEvent,
}

_SWALLOW_DOWN = (
    LLMTextFrame,
    LLMFullResponseStartFrame,
    LLMFullResponseEndFrame,
    TTSStartedFrame,
    TTSStoppedFrame,
)


class PlayerCallbacks:
    """O que a sala quer saber de um player."""

    def __init__(
        self,
        on_audio: Callable[[str, bytes], None],
        on_text: Callable[[str, str], None],
        on_ready: Callable[[str], Awaitable[None]],
        on_error: Callable[[str, str], None],
    ):
        self.on_audio = on_audio
        self.on_text = on_text
        self.on_ready = on_ready
        self.on_error = on_error


class _Ear(FrameProcessor):
    """Entrada do pipeline do player: abre a sessão e recebe o áudio da sala."""

    def __init__(self, player: "LivePlayer"):
        super().__init__(name=f"ear-{player.id}")
        self._player = player

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.UPSTREAM:
            if isinstance(frame, ErrorFrame):
                self._player.cb.on_error(self._player.id, str(frame.error))
            elif isinstance(frame, (TranscriptionFrame, InterimTranscriptionFrame)):
                return  # o que a sessão "ouviu" (mistura da sala) não interessa aqui
        await self.push_frame(frame, direction)
        if isinstance(frame, StartFrame):
            # A sessão Live começa no primeiro LLMContextFrame.
            await self.push_frame(LLMContextFrame(context=LLMContext()))
            self._player.started = True


class _Mouth(FrameProcessor):
    """Saída do pipeline do player: entrega áudio e transcrição para a sala."""

    def __init__(self, player: "LivePlayer"):
        super().__init__(name=f"mouth-{player.id}")
        self._player = player
        self._warned_rate = False

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        await super().process_frame(frame, direction)
        if direction == FrameDirection.DOWNSTREAM:
            if isinstance(frame, SpeechOutputAudioRawFrame):
                if frame.sample_rate != SAMPLE_RATE and not self._warned_rate:
                    self._warned_rate = True
                    logger.warning(f"{self}: sample rate inesperado {frame.sample_rate}")
                self._player.cb.on_audio(self._player.id, frame.audio)
                return
            if isinstance(frame, TTSTextFrame):
                self._player.cb.on_text(self._player.id, frame.text)
                return
            if isinstance(frame, _SWALLOW_DOWN):
                return
        await self.push_frame(frame, direction)


class LivePlayer:
    """Um participante = uma sessão GPT-Live full-duplex."""

    kind = "live"

    def __init__(self, cfg: dict, instructions: str, cb: PlayerCallbacks):
        self.id = cfg["id"]
        self.cfg = cfg
        self.cb = cb
        self.started = False
        self.ready = False
        self._pending: list[tuple[str, str]] = []

        self._llm = OpenAILiveLLMService(
            api_key=os.environ["OPENAI_API_KEY"],
            settings=OpenAILiveLLMService.Settings(
                model=os.getenv("LIVE_MODEL", LIVE_MODEL),
                voice=cfg["voice"] or None,
                system_instruction=instructions,
            ),
        )
        self._ear = _Ear(self)
        self._mouth = _Mouth(self)
        self.worker = PipelineWorker(
            Pipeline([self._ear, self._llm, self._mouth]),
            name=f"player-{self.id}",
            idle_timeout_secs=None,
            enable_rtvi=False,
            params=PipelineParams(
                audio_in_sample_rate=SAMPLE_RATE, audio_out_sample_rate=SAMPLE_RATE
            ),
        )

        @self._llm.event_handler("on_session_started")
        async def _on_session_started(_service, _session):
            self.ready = True
            pending, self._pending = self._pending, []
            for channel, text in pending:
                await self._send(channel, text)
            await self.cb.on_ready(self.id)

    async def start(self) -> None:
        pass  # o runner da sala sobe o worker

    async def stop(self) -> None:
        pass

    async def feed(self, audio: bytes) -> None:
        """Áudio que este player escuta (PCM16 mono 24 kHz, contínuo)."""
        if self.started:
            await self._ear.push_frame(
                InputAudioRawFrame(audio=audio, sample_rate=SAMPLE_RATE, num_channels=1)
            )

    async def append(self, channel: str, text: str, cue: bool = False) -> None:
        """Injeta contexto na sessão: instructions | commentary | thinking."""
        if not self.ready:
            self._pending.append((channel, text))
            return
        await self._send(channel, text)

    async def _send(self, channel: str, text: str) -> None:
        event_cls = _CHANNEL_EVENTS.get(channel, live_events.SessionInstructionsAppendEvent)
        try:
            # limite da API: 500 tokens por append
            await self._llm.send_client_event(event_cls(delegation_id=None, content=text[:1400]))
        except Exception as e:
            self.cb.on_error(self.id, f"append falhou: {e}")


class SimPlayer:
    """Player de mentira: quando recebe a deixa, "fala" um bipe por alguns segundos.

    Serve pra testar fila, mixer e front sem gastar API.
    """

    kind = "sim"

    def __init__(self, cfg: dict, index: int, cb: PlayerCallbacks):
        self.id = cfg["id"]
        self.cfg = cfg
        self.cb = cb
        self.ready = False
        self.worker = None
        self._freq = 220.0 * (1.25**index)
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        self.ready = True
        await self.cb.on_ready(self.id)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()

    async def feed(self, audio: bytes) -> None:
        pass

    async def append(self, channel: str, text: str, cue: bool = False) -> None:
        if cue and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._speak(text))

    async def _speak(self, cue_text: str) -> None:
        await asyncio.sleep(random.uniform(0.25, 0.7))  # "tempo de reação"
        duration = random.uniform(1.4, 2.8)
        chunk = int(SAMPLE_RATE * 0.02)
        total = int(duration / 0.02)
        loop = asyncio.get_running_loop()
        next_t = loop.time()
        self.cb.on_text(self.id, f"(simulado) {self.cfg['name']} falando — deixa: “{cue_text[:70]}”")
        for i in range(total):
            t = (np.arange(chunk) + i * chunk) / SAMPLE_RATE
            # bipe com tremolo, pra parecer "fala"
            env = 0.55 + 0.45 * np.sin(2 * math.pi * 5 * t)
            wave = np.sin(2 * math.pi * self._freq * t) * env * 5000
            self.cb.on_audio(self.id, wave.astype(np.int16).tobytes())
            next_t += 0.02
            await asyncio.sleep(max(0.0, next_t - loop.time()))
