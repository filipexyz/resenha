// Front do experimento: palco, conversa e controles de metodologia. Vanilla JS, sem build.

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text != null) node.textContent = text;
  return node;
};

const state = {
  settings: {},
  playersCfg: [],
  room: null,
  sim: false,
  keys: { openai: false, anthropic: false },
  liveModel: "",
  first: true,
};
let ws = null;
let pc = null; // WebRTC direto
let micTrack = null;
let lkRoom = null; // LiveKit
const connected = () => !!(pc || lkRoom);

// ---------------------------------------------------------------- controles de metodologia

const CONTROLS = [
  {
    title: "Quem controla a vez",
    fields: [
      { key: "mode", type: "seg", label: "Modo da sala", options: { livre: "Livre", dirigido: "Dirigido" },
        help: "Livre: os modelos full-duplex se viram sozinhos. Dirigido: o maestro entrega a vez." },
      { key: "strategy", type: "select", label: "Estratégia da fila", directed: true, options: {
          diretor: "Diretor LLM (1 chamada escolhe a fila)",
          leilao: "Leilão (1 lance por player, em paralelo)",
          mencao: "Menção (quem foi citado) + rodízio",
          round_robin: "Rodízio fixo",
          aleatorio: "Aleatório" } },
      { key: "director_model", type: "select", label: "Modelo do diretor", directed: true, llm: true, options: {
          "claude-haiku-5-5": "Haiku 5.5 (rápido)",
          "claude-sonnet-5-5": "Sonnet 5.5",
          "claude-opus-5-5": "Opus 5.5" } },
      { key: "queue_depth", type: "range", label: "Profundidade da fila", min: 1, max: 5, step: 1, directed: true,
        help: "Quantos falantes o maestro planeja à frente." },
      { key: "replan_each_turn", type: "bool", label: "Replanejar a cada fala", directed: true,
        help: "Desligado: consome a fila inteira antes de decidir de novo." },
      { key: "plan_ahead", type: "bool", label: "Planejar durante a fala", directed: true,
        help: "O diretor decide o próximo enquanto o atual ainda fala (com a transcrição parcial)." },
    ],
  },
  {
    title: "Como a deixa chega",
    fields: [
      { key: "cue_channel", type: "select", label: "Canal da deixa", directed: true, options: {
          instructions: "instructions.append (ordem do sistema)",
          commentary: "commentary.append (algo pra dizer)",
          thinking: "thinking.append (contexto silencioso)" } },
      { key: "cue_style", type: "select", label: "Conteúdo da deixa", directed: true, options: {
          vez: "Só “sua vez”",
          ordem: "Ordem (“você fala depois de X”)",
          ordem_dica: "Ordem + dica do diretor" } },
      { key: "announce_all", type: "bool", label: "Anunciar a fila pra todos", directed: true,
        help: "Os outros recebem, como contexto silencioso, de quem é a vez." },
      { key: "off_turn", type: "select", label: "Fala fora da vez", directed: true, options: {
          segura: "Segura e toca quando a vez liberar",
          muta: "Muta (a fala se perde)",
          passa: "Deixa passar (pode sobrepor)" },
        help: "Segura: ninguém se atropela e a resposta não se perde. Se você falar antes, ela é descartada." },
    ],
  },
  {
    title: "Escuta e humano",
    fields: [
      { key: "ears", type: "select", label: "O que os bots ouvem dos outros bots", options: {
          audio: "Áudio da sala (ouvem as vozes)",
          texto: "Só texto (transcrição via thinking)" },
        help: "O humano sempre chega em áudio." },
      { key: "human_priority", type: "bool", label: "Humano tem prioridade", directed: true,
        help: "Quando você fala, a fila zera e a vez é sua." },
      { key: "barge_ms", type: "range", label: "Quanto falar pra cortar um bot", min: 0, max: 3000, step: 50, unit: "ms", directed: true,
        help: "Sons mais curtos que isso (risada, “aham”, eco da caixa) não tiram a vez de quem está falando." },
      { key: "human_cuts_bot", type: "bool", label: "Humano corta o bot no mix", directed: true,
        help: "Muta todos os bots enquanto você fala." },
      { key: "wait_human", type: "bool", label: "Esperar o humano quando falam com ele", directed: true,
        help: "Se a fala foi dirigida a você, a vez é sua: nenhum bot responde no seu lugar." },
      { key: "human_wait_s", type: "range", label: "Quanto esperar o humano", min: 2, max: 30, step: 1, unit: "s", directed: true,
        help: "Passado esse tempo sem você falar, a conversa segue." },
      { key: "human_name", type: "text", label: "Nome do humano (próxima sala)" },
    ],
  },
  {
    title: "Ritmo",
    fields: [
      { key: "turn_length", type: "select", label: "Tamanho da fala", options: {
          frase: "Uma frase (~5 s)", curta: "Curta (1–2 frases)", livre: "Livre" },
        help: "Vai na deixa e nas regras da sala." },
      { key: "gap_ms", type: "range", label: "Pausa entre falas", min: 0, max: 3000, step: 50, unit: "ms", directed: true },
      { key: "silence_ms", type: "range", label: "Silêncio que encerra a fala", min: 200, max: 3000, step: 50, unit: "ms" },
      { key: "grant_timeout_s", type: "range", label: "Timeout da vez", min: 1, max: 30, step: 1, unit: "s", directed: true,
        help: "Se o player não começar a falar, passa pro próximo." },
      { key: "max_turn_s", type: "range", label: "Máx. por fala", min: 0, max: 120, step: 5, unit: "s", directed: true,
        help: "0 = sem limite. Ao estourar, o maestro pede pra concluir." },
      { key: "max_bot_streak", type: "range", label: "Máx. de bots seguidos", min: 0, max: 20, step: 1, directed: true,
        help: "0 = sem limite. Ao atingir, o diretor reavalia: segue se há algo em aberto, senão um bot te puxa de volta. Só para se você ficar calado duas vezes." },
      { key: "topic", type: "text", label: "Tema", help: "Enviado aos players e ao diretor." },
    ],
  },
];

const fieldNodes = {};

function buildControls() {
  const root = $("controls");
  root.textContent = "";
  for (const group of CONTROLS) {
    const box = el("div", "group");
    box.append(el("h3", null, group.title));
    for (const f of group.fields) {
      const wrap = el("div", `field ${f.type === "bool" ? "bool" : ""}`);
      const label = el("label");
      let input;
      let output = null;
      if (f.type === "bool") {
        input = el("input");
        input.type = "checkbox";
        label.append(input, document.createTextNode(" " + f.label));
        input.onchange = () => sendSettings({ [f.key]: input.checked });
        wrap.append(label);
      } else {
        label.append(el("span", null, f.label));
        if (f.type === "range") {
          output = el("output");
          label.append(output);
        }
        wrap.append(label);
        if (f.type === "seg") {
          input = el("div", "seg");
          for (const [value, text] of Object.entries(f.options)) {
            const b = el("button", null, text);
            b.dataset.value = value;
            b.onclick = () => sendSettings({ [f.key]: value });
            input.append(b);
          }
        } else if (f.type === "select") {
          input = el("select");
          for (const [value, text] of Object.entries(f.options)) {
            const o = el("option", null, text);
            o.value = value;
            input.append(o);
          }
          input.onchange = () => sendSettings({ [f.key]: input.value });
        } else if (f.type === "range") {
          input = el("input");
          input.type = "range";
          input.min = f.min; input.max = f.max; input.step = f.step;
          input.oninput = () => { output.textContent = `${input.value}${f.unit ? " " + f.unit : ""}`; };
          input.onchange = () => sendSettings({ [f.key]: Number(input.value) });
        } else {
          input = el("input");
          input.type = "text";
          input.onchange = () => sendSettings({ [f.key]: input.value });
        }
        wrap.append(input);
      }
      if (f.help) wrap.append(el("small", null, f.help));
      box.append(wrap);
      fieldNodes[f.key] = { f, wrap, input, output };
    }
    root.append(box);
  }
}

function renderControls() {
  const s = state.settings;
  const directed = s.mode === "dirigido";
  const llm = ["diretor", "leilao"].includes(s.strategy);
  for (const { f, wrap, input, output } of Object.values(fieldNodes)) {
    const value = s[f.key];
    if (f.type === "bool") input.checked = !!value;
    else if (f.type === "seg") [...input.children].forEach((b) => b.classList.toggle("on", b.dataset.value === value));
    else if (document.activeElement !== input) input.value = value ?? "";
    if (output) output.textContent = `${value}${f.unit ? " " + f.unit : ""}`;
    wrap.classList.toggle("disabled", (f.directed && !directed) || (f.llm && !llm));
  }
}

function sendSettings(patch) {
  Object.assign(state.settings, patch);
  localStorage.setItem("bpm.settings.v2", JSON.stringify(state.settings));
  renderControls();
  send({ type: "settings", settings: patch });
}

// ---------------------------------------------------------------- websocket de controle

function send(message) {
  if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(message));
}

function connectWs() {
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onmessage = (event) => handle(JSON.parse(event.data));
  ws.onclose = () => setTimeout(connectWs, 1000);
}

function handle(msg) {
  switch (msg.type) {
    case "snapshot":
      state.settings = msg.settings;
      state.playersCfg = msg.players_cfg;
      state.room = msg.room;
      state.sim = msg.sim;
      state.keys = msg.keys;
      state.liveModel = msg.live_model;
      state.livekitUrl = msg.livekit_url;
      state.spend = msg.spend;
      if (state.first) {
        state.first = false;
        restoreSaved();
      }
      $("timeline").textContent = "";
      entryNodes.clear();
      partialNodes.clear();
      for (const item of msg.timeline) handle(item);
      renderAll();
      break;
    case "settings":
      state.settings = msg.settings;
      renderControls();
      break;
    case "players_cfg":
      state.playersCfg = msg.players_cfg;
      renderCast();
      renderStage();
      break;
    case "sim":
      state.sim = msg.sim;
      renderHeader();
      break;
    case "room":
      state.room = msg.room;
      renderStage();
      renderHeader();
      break;
    case "entry":
      addEntry(msg.entry);
      say(msg.entry.speaker, msg.entry.text, 5000);
      break;
    case "entry_update": {
      const node = entryNodes.get(msg.entry.id);
      if (node) node.querySelector(".body").textContent = msg.entry.text;
      break;
    }
    case "partial":
      setPartial(msg.speaker, msg.text);
      if (msg.text) say(msg.speaker, msg.text, 0);
      break;
    case "log":
      addLog(msg.log);
      break;
    case "spend":
      state.spend = msg.spend;
      renderSpend();
      renderHeader();
      break;
  }
}

function restoreSaved() {
  try {
    const settings = JSON.parse(localStorage.getItem("bpm.settings.v2") || "null");
    if (settings) {
      Object.assign(state.settings, settings);
      send({ type: "settings", settings });
    }
    const players = JSON.parse(localStorage.getItem("bpm.players") || "null");
    if (players && players.length) {
      state.playersCfg = players;
      send({ type: "players", players });
    }
  } catch {
    localStorage.removeItem("bpm.settings.v2");
    localStorage.removeItem("bpm.players");
  }
}

// ---------------------------------------------------------------- render

function colorOf(speaker) {
  if (speaker === "human") return "var(--ink)";
  const p = (state.room?.players || state.playersCfg).find((x) => x.id === speaker);
  return p ? p.color : "var(--muted)";
}
function nameOf(speaker) {
  if (speaker === "human") return state.settings.human_name || "Humano";
  const p = (state.room?.players || state.playersCfg).find((x) => x.id === speaker);
  return p ? p.name : speaker;
}

function usd(value) {
  return `US$ ${(value ?? 0).toFixed(2).replace(".", ",")}`;
}

function renderSpend() {
  const sp = state.spend || { sessions: [] };
  $("spend-summary").textContent = `Gastos — hoje ${usd(sp.today_usd)} · total ${usd(sp.total_usd)} (${sp.count ?? 0} salas, ${sp.minutes ?? 0} min)`;
  const rows = $("spend-rows");
  rows.textContent = "";
  for (const r of sp.sessions) {
    const when = new Date(r.started_at * 1000).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
    const row = el("div", "spend-row");
    const note = r.note ? ` · ${r.note}` : r.ended === false ? " · em curso/interrompida" : "";
    row.append(
      el("span", null, when),
      el("span", "muted", `${r.minutes} min · ${r.players} players · ${r.transport}${note}`),
      el("b", null, usd(r.total_usd)),
    );
    row.title = `GPT-Live ${usd(r.live_usd)} + diretor ${usd(r.director_usd)} (${r.director_calls ?? 0} chamadas)`;
    rows.append(row);
  }
  if (!sp.sessions.length) rows.append(el("p", "hint", "Nenhuma sala paga registrada ainda."));
}

function renderAll() {
  renderSpend();
  renderHeader();
  renderControls();
  renderStage();
  renderCast();
}

function renderHeader() {
  const room = state.room;
  const on = connected();
  const viaLivekit = $("transport").value === "livekit";
  const joinable = !on && viaLivekit && room?.kind === "livekit";
  const button = $("connect");
  button.textContent = on ? (lkRoom ? "Sair da sala" : "Encerrar sala") : joinable ? "Entrar na sala" : "Abrir sala";
  button.classList.toggle("on", on);
  $("transport").disabled = on;
  $("transport").title = `LiveKit em ${state.livekitUrl || "?"}`;
  $("sim").checked = state.sim;
  $("sim").disabled = on || !state.keys.openai;
  const via = room ? (room.kind === "livekit" ? `, pela sala LiveKit “${room.room_name}”` : ", por WebRTC direto") : "";
  $("subtitle").textContent = `${state.liveModel} nas vozes, Claude na direção${via}`;
  $("cost").textContent = `sala ${usd(room?.metrics.cost_usd)} · hoje ${usd(state.spend?.today_usd)}`;

  const notes = [];
  if (!state.keys.openai) notes.push("OPENAI_API_KEY não configurada: a sala roda em simulação (bipes no lugar das vozes).");
  if (!state.keys.anthropic) notes.push("ANTHROPIC_API_KEY não configurada: diretor LLM e leilão caem no rodízio.");
  if (notes.length) notes.push("Preencha o .env e reinicie o servidor.");
  $("banner").hidden = notes.length === 0;
  $("banner").textContent = notes.join(" ");
}

// ---- a mesa: lugares em volta, estado de cada um, balões com a fala ao vivo ----

const seatNodes = new Map(); // id → nós do lugar
const bubbleTimers = new Map();
let seatKey = "";

function seatLayout(players) {
  // humano na cabeceira de baixo; os outros num arco por cima da mesa
  const n = players.length;
  const span = n <= 1 ? 0 : Math.min(240, 60 * n);
  const spots = [{ id: "human", angle: 90 }];
  players.forEach((p, i) => {
    const angle = n === 1 ? 270 : 270 - span / 2 + (span * i) / (n - 1);
    spots.push({ id: p.id, angle });
  });
  return spots;
}

function buildSeats(players) {
  const box = $("seats");
  box.textContent = "";
  seatNodes.clear();
  for (const spot of seatLayout(players)) {
    const human = spot.id === "human";
    const seat = el(human ? "div" : "button", `seat ${human ? "human" : ""}`);
    const rad = (spot.angle * Math.PI) / 180;
    seat.style.setProperty("--cos", Math.cos(rad).toFixed(4));
    seat.style.setProperty("--sin", Math.sin(rad).toFixed(4));
    if (Math.sin(rad) > 0.5) seat.classList.add("below"); // embaixo da mesa: balão abre pro lado
    else if (Math.cos(rad) < -0.3) seat.classList.add("left"); // na borda: balão cresce pra dentro
    else if (Math.cos(rad) > 0.3) seat.classList.add("right");
    const chair = el("span", "chair");
    const initial = el("span");
    const ticket = el("span", "ticket");
    const hand = el("span", "hand", "✋");
    hand.hidden = true;
    chair.append(initial, ticket, hand);
    const who = el("span", "who");
    const stateLine = el("span", "state");
    const bubble = el("span", "bubble");
    seat.append(bubble, chair, who, stateLine);
    if (!human) seat.onclick = () => state.room && send({ type: "action", name: "give", data: { id: spot.id } });
    box.append(seat);
    seatNodes.set(spot.id, { seat, initial, ticket, hand, who, stateLine, bubble });
  }
}

function say(speaker, text, lingerMs) {
  const node = seatNodes.get(speaker);
  if (!node) return;
  clearTimeout(bubbleTimers.get(speaker));
  node.bubble.textContent = text || "";
  if (text && lingerMs) bubbleTimers.set(speaker, setTimeout(() => { node.bubble.textContent = ""; }, lingerMs));
}

function renderStage() {
  const room = state.room;
  const s = state.settings;
  const players = room ? room.players : state.playersCfg.filter((p) => p.enabled);
  const directed = s.mode === "dirigido";

  const key = players.map((p) => p.id).join(",");
  if (key !== seatKey || !seatNodes.size) {
    seatKey = key;
    buildSeats(players);
  }

  // o que está em cima da mesa: tema e fila
  $("topic").textContent = s.topic || "";
  const queue = $("queue");
  queue.textContent = "";
  const chip = (id, later) => {
    const c = el("span", `chip ${later ? "later" : ""}`, nameOf(id));
    c.style.setProperty("--c", id === "human" ? "#555" : colorOf(id));
    return c;
  };
  if (!room) queue.append(el("span", null, "Sala fechada"));
  else if (!directed) queue.append(el("span", null, "Modo livre"));
  else {
    if (room.floor) queue.append(chip(room.floor, false));
    else queue.append(el("span", null, room.planning ? "diretor decidindo…" : "ninguém com a vez"));
    for (const item of room.queue) queue.append(el("span", null, "›"), chip(item.id, true));
  }

  // cada lugar
  const order = new Map((room?.queue || []).map((item, i) => [item.id, i + 1]));
  const human = seatNodes.get("human");
  if (human) {
    const name = s.human_name || "Você";
    human.seat.style.setProperty("--c", "#6b6f76");
    human.initial.textContent = name[0].toUpperCase();
    human.who.textContent = name;
    human.seat.classList.toggle("speaking", !!room?.human_speaking);
    human.seat.classList.toggle("floor", room?.floor === "human");
    human.ticket.textContent = order.get("human") || "";
    const crowd = room?.humans?.length > 1 ? `${room.humans.length} humanos` : "você";
    human.stateLine.textContent = room?.human_speaking ? "falando" : room?.floor === "human" ? "sua vez" : crowd;
  }
  for (const p of players) {
    const node = seatNodes.get(p.id);
    if (!node) continue;
    const hasFloor = room?.floor === p.id;
    const audible = p.replaying || (p.speaking && !p.holding && !p.gated);
    node.seat.style.setProperty("--c", p.color);
    node.initial.textContent = p.name[0].toUpperCase();
    node.who.textContent = p.name;
    node.seat.classList.toggle("floor", hasFloor);
    node.seat.classList.toggle("speaking", !!audible);
    node.seat.classList.toggle("off", !!room && !p.ready);
    node.ticket.textContent = directed ? order.get(p.id) || "" : "";
    node.hand.hidden = !p.holding;
    let line = "";
    if (!room) line = p.voice;
    else if (p.error) line = "erro";
    else if (!p.ready) line = "conectando…";
    else if (audible) line = "falando";
    else if (p.holding) line = "na espera";
    else if (p.speaking && p.gated) line = "mutado";
    else if (hasFloor) line = "com a vez";
    node.stateLine.textContent = line;
    const stats = p.stats ? `\n${p.stats.turns} falas · ${p.stats.out_of_turn} fora da vez · ${p.stats.latency_ms ?? "–"} ms até falar` : "";
    node.seat.title = `${p.name} (voz ${p.voice})${p.error ? "\n" + p.error : ""}${stats}\n${p.persona || ""}`;
  }

  let closed = $("scene").querySelector(".closed");
  if (!room && !closed) {
    closed = el("p", "closed", "Sala fechada. Coloque o fone e clique em “Abrir sala”.");
    $("scene").append(closed);
  } else if (room && closed) closed.remove();

  $("kickoff").disabled = $("next").disabled = !room || !directed;

  const metrics = $("metrics");
  metrics.textContent = "";
  if (room) {
    const m = room.metrics;
    const total = room.players.reduce((n, p) => n + p.stats.out_of_turn, 0);
    const items = [
      [m.director_ms != null ? `${m.director_ms} ms` : "–", `diretor (${m.director_calls}×)`],
      [`${total}`, "falas fora da vez"],
      [`${m.overlap_s.toFixed(1)} s`, "de sobreposição"],
      [`${room.bot_streak}`, "bots seguidos"],
    ];
    for (const [value, label] of items) {
      const box = el("span", "metric");
      box.append(el("b", null, value), document.createTextNode(label));
      metrics.append(box);
    }
  }
}

// ---------------------------------------------------------------- conversa

const entryNodes = new Map();
const partialNodes = new Map();

function stick(fn) {
  const t = $("timeline");
  const atBottom = t.scrollHeight - t.scrollTop - t.clientHeight < 80;
  t.querySelector(".empty")?.remove();
  fn(t);
  if (atBottom) t.scrollTop = t.scrollHeight;
}

function entryNode(speaker, text, partial) {
  const node = el("div", `entry ${partial ? "partial" : ""}`);
  node.style.setProperty("--c", colorOf(speaker));
  const body = el("div", "text");
  body.append(el("span", "body", text));
  node.append(el("div", "name", nameOf(speaker)), body);
  return node;
}

function addEntry(entry) {
  setPartial(entry.speaker, "");
  stick((t) => {
    const node = entryNode(entry.speaker, entry.text, false);
    for (const flag of entry.flags || []) node.querySelector(".text").append(el("span", "flag", flag));
    entryNodes.set(entry.id, node);
    t.append(node);
  });
}

function setPartial(speaker, text) {
  const existing = partialNodes.get(speaker);
  if (!text) {
    existing?.remove();
    partialNodes.delete(speaker);
    return;
  }
  if (existing) {
    existing.querySelector(".body").textContent = text;
    return;
  }
  stick((t) => {
    const node = entryNode(speaker, text, true);
    partialNodes.set(speaker, node);
    t.append(node);
  });
}

function addLog(log) {
  stick((t) => {
    const node = el("div", `log ${log.kind}`);
    node.append(el("span", "kind", log.kind), document.createTextNode(log.text));
    if (log.latency_ms != null) node.append(el("span", "ms", `${log.latency_ms} ms`));
    t.append(node);
  });
}

// ---------------------------------------------------------------- elenco

function renderCast() {
  const rows = $("cast-rows");
  rows.textContent = "";
  for (const p of state.playersCfg) {
    const row = el("div", "cast-row");
    const on = el("input"); on.type = "checkbox"; on.checked = p.enabled; on.dataset.k = "enabled";
    const name = el("input"); name.type = "text"; name.value = p.name; name.dataset.k = "name"; name.placeholder = "nome";
    const voice = el("input"); voice.type = "text"; voice.value = p.voice; voice.dataset.k = "voice";
    voice.setAttribute("list", "voices"); voice.placeholder = "voz";
    const persona = el("textarea"); persona.value = p.persona; persona.dataset.k = "persona"; persona.placeholder = "personalidade";
    row.dataset.id = p.id; row.dataset.color = p.color;
    row.append(on, name, voice, persona);
    rows.append(row);
  }
}

function saveCast() {
  const players = [...document.querySelectorAll(".cast-row")].map((row) => ({
    id: row.dataset.id,
    color: row.dataset.color,
    enabled: row.querySelector('[data-k="enabled"]').checked,
    name: row.querySelector('[data-k="name"]').value,
    voice: row.querySelector('[data-k="voice"]').value,
    persona: row.querySelector('[data-k="persona"]').value,
  }));
  localStorage.setItem("bpm.players", JSON.stringify(players));
  send({ type: "players", players });
}

// ---------------------------------------------------------------- áudio (WebRTC)

function setMic(on) {
  if (micTrack) micTrack.enabled = on;
  if (lkRoom) lkRoom.localParticipant.setMicrophoneEnabled(on).catch(() => {});
}

function applyMicMode() {
  setMic($("mic-mode").value === "open");
}

function iceGathered(peer) {
  return new Promise((resolve) => {
    if (peer.iceGatheringState === "complete") return resolve();
    const timer = setTimeout(resolve, 2000);
    peer.addEventListener("icegatheringstatechange", () => {
      if (peer.iceGatheringState === "complete") { clearTimeout(timer); resolve(); }
    });
  });
}

async function openLivekit() {
  const { Room, RoomEvent } = LivekitClient;
  const response = await fetch("/api/livekit/join", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ name: state.settings.human_name }),
  });
  const info = await response.json();
  if (!response.ok || info.error) throw new Error(info.error || `HTTP ${response.status}`);
  const room = new Room({
    audioCaptureDefaults: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
  });
  room
    .on(RoomEvent.TrackSubscribed, (track) => {
      if (track.kind !== "audio") return;
      const node = track.attach();
      node.dataset.livekit = "1";
      document.body.append(node);
    })
    .on(RoomEvent.TrackUnsubscribed, (track) => track.detach().forEach((node) => node.remove()))
    .on(RoomEvent.Disconnected, () => closeRoom(false));
  lkRoom = room;
  await room.connect(info.url, info.token);
  await room.startAudio();
  // publica a trilha (pede permissão do mic) e depois aplica o modo escolhido
  await room.localParticipant.setMicrophoneEnabled(true);
  applyMicMode();
}

async function openRoom() {
  const button = $("connect");
  button.disabled = true;
  try {
    if ($("transport").value === "livekit") {
      await openLivekit();
      button.disabled = false;
      renderHeader();
      return;
    }
    const stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    micTrack = stream.getAudioTracks()[0];
    applyMicMode();
    pc = new RTCPeerConnection();
    pc.addTransceiver(micTrack, { direction: "sendrecv", streams: [stream] });
    pc.ontrack = (event) => { $("audio").srcObject = event.streams[0] || new MediaStream([event.track]); };
    pc.onconnectionstatechange = () => {
      if (pc && ["failed", "closed", "disconnected"].includes(pc.connectionState)) closeRoom(false);
    };
    await pc.setLocalDescription(await pc.createOffer());
    await iceGathered(pc);
    const response = await fetch("/api/offer", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ sdp: pc.localDescription.sdp, type: pc.localDescription.type }),
    });
    const answer = await response.json();
    if (!response.ok || answer.error) throw new Error(answer.error || `HTTP ${response.status}`);
    await pc.setRemoteDescription(answer);
  } catch (error) {
    closeRoom(false);
    addLog({ kind: "erro", text: `Não consegui abrir a sala: ${error.message}` });
  }
  button.disabled = false;
  renderHeader();
}

function closeRoom(tellServer = true) {
  if (lkRoom) {
    // na LiveKit só saímos: a sala fecha sozinha quando o último humano sai
    const room = lkRoom;
    lkRoom = null;
    room.disconnect();
    document.querySelectorAll("audio[data-livekit]").forEach((node) => node.remove());
    renderHeader();
    return;
  }
  if (tellServer) send({ type: "action", name: "stop" });
  micTrack?.stop();
  micTrack = null;
  pc?.close();
  pc = null;
  renderHeader();
}

// ---------------------------------------------------------------- eventos de UI

$("connect").onclick = () => (connected() ? closeRoom() : openRoom());
$("transport").value = localStorage.getItem("bpm.transport") || "webrtc";
$("transport").onchange = (e) => {
  localStorage.setItem("bpm.transport", e.target.value);
  renderHeader();
};
$("sim").onchange = (e) => send({ type: "sim", sim: e.target.checked });
$("mic-mode").onchange = applyMicMode;
$("kickoff").onclick = () => send({ type: "action", name: "kickoff" });
$("next").onclick = () => send({ type: "action", name: "next" });
$("clear").onclick = () => send({ type: "clear" });
$("show-logs").onchange = (e) => $("timeline").classList.toggle("no-logs", !e.target.checked);
$("cast-save").onclick = saveCast;
$("cast-reset").onclick = () => {
  localStorage.removeItem("bpm.players");
  send({ type: "players", players: [] }); // lista vazia = servidor devolve o padrão
};

const typing = () => ["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName);
document.addEventListener("keydown", (e) => {
  if (e.code === "Space" && $("mic-mode").value === "ptt" && connected() && !typing()) {
    e.preventDefault();
    if (!e.repeat) setMic(true);
  }
});
document.addEventListener("keyup", (e) => {
  if (e.code === "Space" && $("mic-mode").value === "ptt" && connected()) setMic(false);
});

$("toggle-board").onclick = () => {
  const hidden = $("layout").classList.toggle("no-board");
  $("toggle-board").setAttribute("aria-pressed", String(!hidden));
  localStorage.setItem("bpm.board", hidden ? "0" : "1");
};
if (localStorage.getItem("bpm.board") === "0") $("toggle-board").click();

buildControls();
connectWs();
