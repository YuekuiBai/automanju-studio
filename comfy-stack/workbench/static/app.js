/* Local Studio · 自由画布 + AI 漫剧工坊 */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const FPS = 24;

function toast(msg, err = false) {
  const t = $("#toast");
  t.textContent = msg;
  t.className = "toast show" + (err ? " err" : "");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => (t.className = "toast"), 3400);
}

const isImageFile = (name) => /\.(png|jpe?g|webp)$/i.test(name || "");
const mediaUrl = (m) => m
  ? `/api/media?filename=${encodeURIComponent(m.filename)}&subfolder=${encodeURIComponent(m.subfolder || "")}&type=${encodeURIComponent(m.type || "output")}`
  : "";
const outputUrl = (o) => mediaUrl(o);
const fmtSize = (n) => `${((n || 0) / 1e6).toFixed(1)} MB`;
function uid(p = "i") { return p + Math.random().toString(36).slice(2, 10); }

/* ================= 模型定义 ================= */
const VIDEO_ENGINES = ["h3", "ltx", "hy", "wan"];
const IMAGE_ENGINES = ["flux3", "qwen"];

const ENGINES = {
  h3: {
    label: "MiniMax H3", short: "H3", mark: "H3", sparse: true, turbo: true, steps: true, fps: 24,
    modes: ["t2v", "i2v", "r2v"],
    ratios: [["1344x768", "16:9"], ["768x1344", "9:16"], ["768x768", "1:1"], ["1024x768", "4:3"]],
    footnote: "本地权重输出 768p 短边、最长 15 秒；2K 与 Context-IR 需走 MiniMax API。",
    frames: (d) => alignFrames(d),
  },
  ltx: {
    label: "LTX-2.5", short: "LTX", mark: "L2", sparse: true, turbo: false, steps: false, fps: 24,
    modes: ["t2v", "i2v"],
    ratios: [["1280x704", "16:9"], ["704x1280", "9:16"], ["1024x1024", "1:1"], ["1152x704", "3:2"]],
    footnote: "LTX-2.5 蒸馏版：双阶段采样 + 音画同步生成，建议 720p / 5–10 秒。",
    frames: (d) => Math.round(d * 24) + 1,
  },
  hy: {
    label: "HunyuanVideo 1.5", short: "Hunyuan", mark: "HY", sparse: false, turbo: false, steps: true, fps: 24,
    modes: ["t2v", "i2v"],
    ratios: [["1280x720", "16:9"], ["720x1280", "9:16"], ["960x960", "1:1"], ["1024x576", "16:9"]],
    footnote: "HunyuanVideo 1.5 · 8.3B，720p 单阶段；图生视频用首帧锚定。",
    frames: (d) => Math.round(d * 24) + 1,
  },
  wan: {
    label: "Wan 2.2 A14B", short: "Wan", mark: "W2", sparse: false, turbo: true, steps: true, fps: 16,
    modes: ["t2v", "i2v"],
    ratios: [["832x480", "16:9"], ["480x832", "9:16"], ["640x640", "1:1"], ["1280x720", "16:9"]],
    footnote: "Wan 2.2 A14B 高噪/低噪双阶段；Turbo 为 lightx2v 4 步 LoRA。",
    frames: (d) => 4 * Math.floor(Math.round(d * 16) / 4) + 1,
  },
  flux3: {
    label: "FLUX.3 Klein", short: "FLUX.3", mark: "F3", kind: "image", sparse: false, turbo: false, steps: true, fps: 24,
    defaultSteps: 15,
    modes: ["t2i"],
    ratios: [["1344x768", "16:9"], ["1024x1024", "1:1"], ["768x1344", "9:16"], ["1024x768", "4:3"]],
    footnote: "FLUX.3 Klein · 5.6B int8，15 步出图；出图后立即卸载，再装载视频模型。",
    frames: () => 0,
  },
  qwen: {
    label: "Qwen-Image 2512", short: "Qwen", mark: "QI", kind: "image", sparse: false, turbo: false, steps: true, fps: 24,
    defaultSteps: 20,
    modes: ["t2i"],
    ratios: [["1664x928", "16:9"], ["1328x1328", "1:1"], ["928x1664", "9:16"], ["1328x992", "4:3"]],
    footnote: "Qwen-Image 2512 fp8，中文提示词友好，20 步；出图后立即卸载。",
    frames: () => 0,
  },
};

const ENGINE_INFO = {
  h3: { label: "MiniMax H3", size: "约 40 GB", load: "40–90 秒" },
  ltx: { label: "LTX-2.5", size: "约 34 GB", load: "40–90 秒" },
  hy: { label: "HunyuanVideo 1.5", size: "约 28 GB", load: "40–90 秒" },
  wan: { label: "Wan 2.2 A14B", size: "约 44 GB", load: "60–120 秒" },
  flux3: { label: "FLUX.3 Klein", size: "约 12 GB", load: "20–60 秒" },
  qwen: { label: "Qwen-Image 2512", size: "约 20 GB", load: "30–70 秒" },
};

const isImageEngine = (e) => (ENGINES[e] || {}).kind === "image";
function alignFrames(dur) {
  let n = Math.max(5, Math.round(dur * FPS));
  while (n % 17 !== 5) n += 1;
  return n;
}
function ratioFor(engine, aspect) {
  const list = (ENGINES[engine] || ENGINES.h3).ratios;
  const hit = list.find(([, l]) => l === aspect || l.split(":")[0] === String(aspect).split(":")[0]);
  return (hit || list[0])[0];
}

/* ================= 自由创作状态 ================= */
const state = {
  engine: "h3", mode: "t2v", prompt: "", ratio: "1344x768", duration: 5,
  steps: 20, seed: -1, turbo: false, sparse: true, refSize: "match",
  styleLora: "none",
  refs: { first: null, last: null, images: [], audios: [] },
  cards: [], order: [], view: { x: 40, y: 40, z: 1 }, libFilter: "all",
};

const PRESETS = {
  cinematic: `Cinematic photoreal film still, 35mm grain, soft volumetric light, shallow depth of field.

Timeline:
[0s-2s] A lone astronaut stands at the edge of a salt flat at dawn, suit fabric rippling in the wind, slow push-in.
[2s-3.5s] Close-up on the helmet visor reflecting a rising orange sun.
[3.5s-5s] Wide shot, the astronaut walks toward the horizon, long shadows stretching behind.

Camera: slow dolly in, then cut to wide.
Audio: low ambient wind, distant metallic creaks, a slow synth drone building.`,
  product: `Premium product commercial, glossy studio lighting, macro detail, clean gradient background.

Timeline:
[0s-1.5s] A glass perfume bottle rotates slowly on a black reflective pedestal.
[1.5s-3s] Water droplets slide down the glass, light refracts into amber highlights.
[3s-5s] The bottle settles center frame, logo faces camera, soft rim light flares.

Camera: macro orbit, subtle push-in, locked final frame.
Audio: crisp droplet sounds, deep bass hit on the final frame, minimal ambient pad.`,
  anime: `Japanese anime film style, hand-painted backgrounds, crisp cel shading, warm afternoon light.

Timeline:
[0s-2s] A girl in a school uniform runs up a hillside stairway, petals swirling past her.
[2s-3.5s] She stops at the top, breathing hard, and looks back over the town.
[3.5s-5s] Cut to a wide shot of the town under a huge golden sky, clouds drifting.

Camera: tracking shot beside her, then cut to static wide.
Audio: footsteps, wind, distant train bell, soft piano melody.`,
  multi: `Stylized cinematic short, consistent character, neon-lit rainy city.

Timeline:
[0s-2s] CUT 1 — A courier in a yellow raincoat walks through a crowded night market, neon reflections on wet asphalt. Camera: handheld follow.
[2s-3.5s] CUT 2 — Close-up of a paper package changing hands under an umbrella. Camera: static, shallow focus.
[3.5s-5s] CUT 3 — The courier looks up at a towering holographic billboard as rain intensifies. Camera: slow tilt up.

Audio: rain, market chatter, distant synth, a single deep drum hit at the final cut.`,
};

function saveFree() {
  try {
    localStorage.setItem("h3-studio", JSON.stringify({
      cards: state.cards, order: state.order, view: state.view,
      engine: state.engine, sparse: state.sparse, mode: state.mode,
      ratio: state.ratio, duration: state.duration, steps: state.steps,
      turbo: state.turbo, prompt: state.prompt, styleLora: state.styleLora,
    }));
  } catch (e) { /* ignore */ }
}
function restoreFree() {
  try {
    const s = JSON.parse(localStorage.getItem("h3-studio") || "null");
    if (!s) return;
    Object.assign(state, {
      cards: s.cards || [], order: s.order || [], view: s.view || state.view,
      engine: s.engine || "h3", sparse: s.sparse !== false,
      mode: s.mode || "t2v", ratio: s.ratio || "1344x768",
      duration: s.duration || 5, steps: s.steps || 20,
      turbo: !!s.turbo, prompt: s.prompt || "", styleLora: s.styleLora || "none",
    });
  } catch (e) { /* ignore */ }
}

/* ================= 视图切换 ================= */
function setPage(view) {
  document.body.dataset.view = view;
  $$("#nav [data-view]").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
  if (view === "library") renderLibrary();
  if (view === "jobs") renderJobs();
}

function setCanvasMode(mode) {
  document.body.dataset.cmode = mode;
  $$("#canvas-modes button").forEach((b) => b.classList.toggle("active", b.dataset.cmode === mode));
  $("#free-workspace").classList.toggle("active", mode === "free");
  $("#manga-workspace").classList.toggle("active", mode === "manga");
  $("#modebar-tools").style.display = mode === "manga" ? "flex" : "none";
  $("#modebar-info").textContent = mode === "manga"
    ? "剧本 → 人物 / 道具 / 场景 → 分镜图 → 分镜视频 · 严格串行单模型"
    : "视频与图片模型分组管理 · 同一时间只驻留一个模型";
  try { localStorage.setItem("h3-canvas-mode", mode); } catch (e) { /* ignore */ }
  if (mode === "manga") {
    if (!mg.projects.length) loadProjects();
    else renderManga();
  }
}

/* ================= 确认框 ================= */
function askConfirm(title, text) {
  return new Promise((resolve) => {
    const modal = $("#confirm-modal");
    $("#confirm-title").textContent = title;
    $("#confirm-text").textContent = text;
    modal.classList.add("open");
    const finish = (val) => {
      modal.classList.remove("open");
      $("#confirm-ok").onclick = null;
      $("#confirm-cancel").onclick = null;
      resolve(val);
    };
    $("#confirm-ok").onclick = () => finish(true);
    $("#confirm-cancel").onclick = () => finish(false);
  });
}

/* ================= 自由创作：引擎 ================= */
function buildEngineButtons() {
  $("#video-engines").innerHTML = VIDEO_ENGINES
    .map((e) => `<button data-engine="${e}">${ENGINES[e].short}</button>`).join("");
  $("#image-engines").innerHTML = IMAGE_ENGINES
    .map((e) => `<button data-engine="${e}">${ENGINES[e].short}</button>`).join("");
  $$("#video-engines button, #image-engines button").forEach((b) => {
    b.onclick = () => requestEngineSwitch(b.dataset.engine);
  });
}

function setResident(engine) {
  state.resident = engine || null;
  const chip = $("#chip-model");
  if (!chip) return;
  if (!engine) {
    chip.textContent = "模型 未加载";
    chip.style.color = "var(--muted)";
  } else {
    chip.textContent = "模型 " + ((ENGINES[engine] || {}).label || engine);
    chip.style.color = "var(--ok)";
  }
}

async function requestEngineSwitch(engine) {
  if (engine === state.engine) return;
  const info = ENGINE_INFO[engine] || { label: engine, size: "若干 GB", load: "数十秒" };
  const busy = state.cards.filter((c) => c.status === "running" || c.status === "queued").length;
  const ok = await askConfirm(
    `切换到 ${info.label}？`,
    `切换会卸载当前常驻模型并释放显存（${info.size}），新模型在下次生成时才加载，首次约 ${info.load}。` +
    (isImageEngine(engine) ? "\n图片生成完成后会自动卸载，供后续视频模型使用。" : "") +
    (busy ? `\n当前有 ${busy} 个任务在跑或排队，它们会继续执行，不会被中断；` : "\n") +
    "确认后只影响之后新建的任务。"
  );
  if (!ok) return;
  setEngine(engine);
  if (!busy) {
    try {
      await fetch("/api/unload", { method: "POST" });
      setResident(null);
      toast(`已切换到 ${info.label}，旧模型已卸载，首次生成会重新加载`);
    } catch (e) {
      toast(`已切换到 ${info.label}`);
    }
  } else {
    toast(`已切换到 ${info.label}，当前任务完成后生效`);
  }
}

function setEngine(engine, silent = false) {
  const prevMeta = ENGINES[state.engine] || ENGINES.h3;
  state.engine = engine;
  const meta = ENGINES[engine] || ENGINES.h3;
  const isImage = meta.kind === "image";
  $$("#video-engines button, #image-engines button")
    .forEach((b) => b.classList.toggle("active", b.dataset.engine === engine));
  if (!meta.ratios.some(([r]) => r === state.ratio)) state.ratio = meta.ratios[0][0];
  const chips = $("#ratio-chips");
  chips.innerHTML = meta.ratios
    .map(([r, label]) => `<button data-ratio="${r}" class="${r === state.ratio ? "active" : ""}">${label}</button>`)
    .join("");
  $$("#ratio-chips button").forEach((b) => {
    b.onclick = () => { state.ratio = b.dataset.ratio; syncControls(); saveFree(); };
  });

  $$("#mode-seg button").forEach((b) => {
    const ok = meta.modes.includes(b.dataset.mode);
    b.disabled = !ok;
    b.style.opacity = ok ? "" : "0.35";
  });
  if (!meta.modes.includes(state.mode)) {
    if (isImage) state.mode = "t2i";
    else setMode(meta.modes[0]);
  }
  if (!silent && (isImage || prevMeta.kind === "image")) {
    state.steps = isImage ? (meta.defaultSteps || 15) : 20;
  }
  $("#dur-block").style.display = isImage ? "none" : "";
  $("#mode-seg").style.display = isImage ? "none" : "";
  $("#refs-block").style.display = isImage ? "none" : (state.mode === "t2v" ? "none" : "");
  $("#turbo-row").style.display = meta.turbo ? "" : "none";
  $("#turbo-note").textContent = engine === "wan"
    ? "lightx2v 4 步 LoRA，画质略降"
    : (state.mode === "r2v" ? "Ref2V 4 步，画质略降" : "FL2V 8 步，画质略降");
  $("#sparse-row").style.display = meta.sparse ? "" : "none";
  $("#sparse-note").textContent = engine === "ltx"
    ? "Sol-Attn · tau 1.3，长序列约 2× 提速"
    : "Sol-Attn · tau 1.3，1344p 实测约 2× 提速";
  $("#steps").closest(".field").style.display = meta.steps ? "" : "none";
  $("#refsize-field").style.display = (engine === "h3" && state.mode === "r2v") ? "" : "none";
  $("#btn-generate span").textContent = isImage ? "生成图片" : "生成";
  $("#prompt").placeholder = isImage
    ? "描述画面主体、风格、光线、镜头与构图；中文提示词建议用 Qwen-Image。"
    : "描述镜头、主体动作、运镜、对白、音效和音乐。H3 对时间线结构很敏感，建议写：[0s-2s] … [2s-5s] … Audio: …";
  $(".footnote", $("#panel")).textContent = meta.footnote;
  $("#brand-sub").textContent = `${meta.label} · 本地画布工作台`;
  $("#brand-mark").textContent = meta.mark;
  document.title = `Local Studio · ${meta.label}`;
  saveFree();
  syncControls();
}

function setMode(mode) {
  state.mode = mode;
  $$("#mode-seg button").forEach((b) => b.classList.toggle("active", b.dataset.mode === mode));
  $("#refs-block").style.display = mode === "t2v" ? "none" : "";
  $("#refsize-field").style.display = (state.engine === "h3" && mode === "r2v") ? "" : "none";
  $("#turbo-note").textContent = state.engine === "wan"
    ? "lightx2v 4 步 LoRA，画质略降"
    : (mode === "r2v" ? "Ref2V 4 步，画质略降" : "FL2V 8 步，画质略降");
  renderRefs();
  if (state.turbo) $("#steps").value = (state.engine === "wan" || mode === "r2v") ? 4 : 8;
  saveFree();
}

function renderRefs() {
  const area = $("#refs-area");
  area.innerHTML = "";
  if (state.mode === "i2v") {
    $("#refs-title").textContent = "关键帧";
    $("#refs-hint").textContent = "首帧必填，尾帧可选";
    area.appendChild(dropZone("first", "首帧", state.refs.first, false));
    area.appendChild(dropZone("last", "尾帧（可选）", state.refs.last, false));
  } else if (state.mode === "r2v") {
    $("#refs-title").textContent = "参考素材";
    $("#refs-hint").textContent = `图片 ${state.refs.images.length}/4 · 音频 ${state.refs.audios.length}/2`;
    state.refs.images.forEach((f, i) => area.appendChild(dropZone(`img:${i}`, `Picture ${i + 1}`, f, false)));
    if (state.refs.images.length < 4) area.appendChild(dropZone("img:new", "+ 参考图", null, false));
    state.refs.audios.forEach((f, i) => area.appendChild(dropZone(`aud:${i}`, `Audio ${i + 1}`, f, false, true)));
    if (state.refs.audios.length < 2) area.appendChild(dropZone("aud:new", "+ 参考音频", null, false, true));
  }
}

function dropZone(key, label, value, wide, isAudio = false) {
  const el = document.createElement("div");
  el.className = "drop" + (wide ? " wide" : "");
  el.dataset.key = key;
  if (value) {
    if (isAudio) {
      el.innerHTML = `<div class="tag">${esc(label)}</div><div style="font-size:10px;color:#c6c9d0;padding:0 6px;word-break:break-all">${esc(value.split("/").pop())}</div><button class="rm">✕</button>`;
    } else {
      el.innerHTML = `<img src="/api/input_media?filename=${encodeURIComponent(value)}" alt=""><div class="tag">${esc(label)}</div><button class="rm">✕</button>`;
    }
    el.querySelector(".rm").onclick = (e) => {
      e.stopPropagation();
      if (key === "first") state.refs.first = null;
      else if (key === "last") state.refs.last = null;
      else if (key.startsWith("img:")) state.refs.images.splice(+key.split(":")[1], 1);
      else if (key.startsWith("aud:")) state.refs.audios.splice(+key.split(":")[1], 1);
      renderRefs();
    };
  } else {
    el.innerHTML = `<span>${esc(label)}</span>`;
  }
  el.onclick = () => {
    if (value) return;
    pickFile(isAudio ? "audio" : "image", (name) => {
      if (key === "first") state.refs.first = name;
      else if (key === "last") state.refs.last = name;
      else if (key === "img:new") state.refs.images.push(name);
      else if (key === "aud:new") state.refs.audios.push(name);
      renderRefs();
      saveFree();
    });
  };
  el.ondragover = (e) => { e.preventDefault(); el.classList.add("over"); };
  el.ondragleave = () => el.classList.remove("over");
  el.ondrop = (e) => {
    e.preventDefault(); el.classList.remove("over");
    const f = e.dataTransfer.files?.[0];
    if (f) uploadFile(f, isAudio ? "audio" : "image", (name) => {
      if (key === "first") state.refs.first = name;
      else if (key === "last") state.refs.last = name;
      else if (key === "img:new") state.refs.images.push(name);
      else if (key === "aud:new") state.refs.audios.push(name);
      renderRefs(); saveFree();
    });
  };
  return el;
}

function pickFile(kind, cb) {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = kind === "audio" ? "audio/*" : "image/*";
  input.onchange = () => { if (input.files[0]) uploadFile(input.files[0], kind, cb); };
  input.click();
}

async function uploadFile(file, kind, cb) {
  const fd = new FormData();
  fd.append("file", file);
  fd.append("kind", kind);
  toast("上传中…");
  try {
    const r = await fetch("/api/upload", { method: "POST", body: fd });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "上传失败");
    cb(d.name);
    toast("已上传");
  } catch (e) {
    toast(e.message || "上传失败", true);
  }
}

function collectParams() {
  const [w, h] = state.ratio.split("x").map(Number);
  return {
    engine: state.engine, mode: state.mode, prompt: state.prompt.trim(),
    width: w, height: h, duration: state.duration,
    steps: Number($("#steps").value) || 20,
    seed: Number($("#seed").value),
    turbo: state.turbo,
    style_lora: state.styleLora,
    sparse_tau: (ENGINES[state.engine] || {}).sparse && state.sparse ? 1.3 : null,
    ref_image_size: state.refSize,
    first_frame: state.refs.first, last_frame: state.refs.last,
    ref_images: state.refs.images, ref_audios: state.refs.audios,
  };
}

async function generate() {
  const p = collectParams();
  const isImage = isImageEngine(p.engine);
  if (!p.prompt) return toast("先写提示词", true);
  if (!isImage && state.mode === "i2v" && !p.first_frame) return toast("图生视频需要首帧", true);
  if (!isImage && state.mode === "r2v" && !p.ref_images.length && !p.ref_audios.length) return toast("参考生视频至少上传一张参考图", true);
  const btn = $("#btn-generate");
  btn.disabled = true;
  try {
    const r = await fetch("/api/generate", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(p),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "提交失败");
    addCard({
      id: d.prompt_id, prompt: p.prompt, mode: isImage ? "t2i" : p.mode, engine: p.engine,
      params: { seed: d.seed, steps: d.steps, length: isImage ? 0 : d.length, width: p.width, height: p.height, duration: isImage ? 0 : d.duration },
      turbo: p.turbo, status: "queued", outputs: [], created: Date.now() / 1000,
    });
    toast(`已入队 · seed ${d.seed}`);
    setResident(p.engine);
  } catch (e) {
    toast(String(e.message || e), true);
  } finally {
    btn.disabled = false;
  }
}

/* ================= 画布卡片 ================= */
function nextPosition() {
  const n = state.cards.length;
  return { x: 60 + (n % 3) * 360, y: 40 + Math.floor(n / 3) * 330 };
}
function addCard(c) {
  const pos = nextPosition();
  c.x = pos.x; c.y = pos.y;
  state.cards.push(c);
  state.order.push(c.id);
  renderCards();
  saveFree();
}
function cardById(id) { return state.cards.find((c) => c.id === id); }

function renderCards() {
  const world = $("#world");
  const seen = new Set();
  for (const c of state.cards) {
    seen.add(c.id);
    let el = world.querySelector(`[data-id="${c.id}"]`);
    if (!el) {
      el = document.createElement("div");
      el.className = "card";
      el.dataset.id = c.id;
      el.innerHTML = `
        <div class="card-head">
          <span class="badge"></span>
          <span class="card-title"></span>
          <span class="card-meta"></span>
        </div>
        <div class="card-body"></div>
        <div class="card-prompt"></div>
        <div class="card-foot">
          <button class="icon-btn act-continue" title="用最后一帧续写">↳</button>
          <button class="icon-btn act-regen" title="用相同参数再生成">⟳</button>
          <button class="icon-btn act-download" title="下载">↓</button>
          <button class="icon-btn act-timeline" title="加入时间线">☰</button>
          <span class="grow"></span>
          <button class="icon-btn act-del" title="移除">✕</button>
        </div>`;
      makeDraggable(el);
      world.appendChild(el);
    }
    el.style.left = c.x + "px";
    el.style.top = c.y + "px";
    el.className = "card " + (c.status === "queued" || c.status === "running" ? "pending " : "") + (c.status === "error" ? "failed" : "");
    const engMeta = ENGINES[c.engine] || ENGINES.h3;
    const isImageCard = engMeta.kind === "image";
    const firstOut = c.outputs && c.outputs[0];
    $(".badge", el).textContent = isImageCard ? `${engMeta.mark} T2I` : (c.engine === "ltx" ? "LTX " : "") + c.mode.toUpperCase();
    $(".badge", el).className = "badge " + c.mode;
    $(".card-title", el).textContent = c.prompt.slice(0, 40) || "未命名";
    const p = c.params || {};
    $(".card-meta", el).textContent = isImageCard
      ? `${p.width}×${p.height} · 图片`
      : `${p.width}×${p.height} · ${((p.length || 0) / FPS).toFixed(1)}s`;
    $(".card-prompt", el).textContent = c.prompt;
    const body = $(".card-body", el);
    if (firstOut) {
      const url = outputUrl(firstOut);
      if (body.dataset.url !== url) {
        body.dataset.url = url;
        body.innerHTML = isImageFile(firstOut.filename)
          ? `<img src="${url}" alt="">`
          : `<video src="${url}" controls loop preload="metadata" playsinline></video>`;
      }
    } else if (c.status === "error") {
      body.innerHTML = `<div class="error-msg">生成失败<br>${esc(c.error || "")}</div>`;
    } else {
      const pct = c.progress ? Math.min(100, Math.round((c.progress.value / Math.max(1, c.progress.max)) * 100)) : 0;
      body.innerHTML = `<div class="stage-indicator">
        <div class="ring"></div>
        <p>${c.status === "running" ? (pct ? `采样中 ${pct}%` : "采样中…") : "排队中…"}</p>
        <div class="progress"><i style="width:${pct}%"></i></div>
      </div>`;
    }
    $(".act-regen", el).onclick = () => regenerate(c);
    const cont = $(".act-continue", el);
    if (isImageCard) {
      cont.textContent = "▶";
      cont.title = "用这张图生成视频（流水线）";
      cont.onclick = () => openPipeline(c);
    } else {
      cont.textContent = "↳";
      cont.title = "用最后一帧续写";
      cont.onclick = async () => {
        if (!c.outputs?.length) return toast("成片后才能续写");
        try {
          const o = c.outputs[0];
          const r = await fetch(`/api/lastframe?filename=${encodeURIComponent(o.filename)}&subfolder=${encodeURIComponent(o.subfolder || "")}`);
          const d = await r.json();
          if (!r.ok) throw new Error(d.detail || "取帧失败");
          state.mode = "i2v";
          state.refs.first = d.name;
          state.prompt = c.prompt;
          $("#prompt").value = state.prompt;
          $("#prompt-count").textContent = `${state.prompt.length} 字`;
          setMode("i2v");
          syncControls();
          saveFree();
          toast("已把最后一帧设为首帧，改好提示词后点生成");
        } catch (e) {
          toast(String(e.message || e), true);
        }
      };
    }
    $(".act-timeline", el).style.display = isImageCard ? "none" : "";
    $(".act-download", el).onclick = () => {
      if (!c.outputs?.length) return toast("还没有成片");
      const a = document.createElement("a");
      a.href = outputUrl(c.outputs[0]); a.download = c.outputs[0].filename; a.click();
    };
    $(".act-timeline", el).onclick = () => {
      if (!c.outputs?.length) return toast("成片后才能加入时间线");
      if (!state.order.includes(c.id)) state.order.push(c.id);
      renderTimeline(); saveFree(); toast("已加入时间线");
    };
    $(".act-del", el).onclick = () => {
      state.cards = state.cards.filter((x) => x.id !== c.id);
      state.order = state.order.filter((x) => x !== c.id);
      el.remove(); renderTimeline(); saveFree();
    };
  }
  for (const el of $$(".card", world)) {
    if (!seen.has(el.dataset.id)) el.remove();
  }
  $("#canvas-hint").classList.toggle("hide", state.cards.length > 0);
}

function regenerate(c) {
  const eng = c.engine || state.engine;
  if (eng !== state.engine) setEngine(eng, true);
  const isImage = isImageEngine(eng);
  state.mode = isImage ? "t2i" : c.mode;
  state.prompt = c.prompt;
  state.ratio = `${c.params.width}x${c.params.height}`;
  if (!isImage) state.duration = (c.params.length || 124) / FPS;
  state.turbo = !!c.turbo;
  state.seed = Math.floor(Math.random() * 9e15);
  $("#prompt").value = state.prompt;
  syncControls();
  generate();
}

function makeDraggable(el) {
  const head = $(".card-head", el);
  head.addEventListener("pointerdown", (e) => {
    if (e.target.closest("button")) return;
    e.preventDefault();
    const c = cardById(el.dataset.id);
    const start = { x: e.clientX, y: e.clientY, cx: c.x, cy: c.y };
    head.setPointerCapture(e.pointerId);
    const move = (ev) => {
      c.x = start.cx + (ev.clientX - start.x) / state.view.z;
      c.y = start.cy + (ev.clientY - start.y) / state.view.z;
      el.style.left = c.x + "px";
      el.style.top = c.y + "px";
    };
    const up = () => {
      head.removeEventListener("pointermove", move);
      head.removeEventListener("pointerup", up);
      saveFree();
    };
    head.addEventListener("pointermove", move);
    head.addEventListener("pointerup", up);
  });
}

function applyView() {
  const { x, y, z } = state.view;
  $("#world").style.transform = `translate(${x}px, ${y}px) scale(${z})`;
  $("#zoom-label").textContent = Math.round(z * 100) + "%";
}

function setupCanvas() {
  const stage = $("#stage");
  let pan = null;
  stage.addEventListener("pointerdown", (e) => {
    if (e.target.closest(".card") || e.target.closest(".canvas-toolbar")) return;
    pan = { x: e.clientX, y: e.clientY, vx: state.view.x, vy: state.view.y };
    stage.classList.add("dragging");
  });
  window.addEventListener("pointermove", (e) => {
    if (!pan) return;
    state.view.x = pan.vx + (e.clientX - pan.x);
    state.view.y = pan.vy + (e.clientY - pan.y);
    applyView();
  });
  window.addEventListener("pointerup", () => {
    if (pan) { pan = null; stage.classList.remove("dragging"); saveFree(); }
  });
  stage.addEventListener("wheel", (e) => {
    e.preventDefault();
    const rect = stage.getBoundingClientRect();
    const mx = e.clientX - rect.left, my = e.clientY - rect.top;
    const factor = e.deltaY < 0 ? 1.1 : 1 / 1.1;
    const nz = Math.min(2.2, Math.max(0.25, state.view.z * factor));
    const k = nz / state.view.z;
    state.view.x = mx - (mx - state.view.x) * k;
    state.view.y = my - (my - state.view.y) * k;
    state.view.z = nz;
    applyView();
    clearTimeout(setupCanvas._t);
    setupCanvas._t = setTimeout(saveFree, 300);
  }, { passive: false });

  $("#zoom-in").onclick = () => { state.view.z = Math.min(2.2, state.view.z * 1.15); applyView(); };
  $("#zoom-out").onclick = () => { state.view.z = Math.max(0.25, state.view.z / 1.15); applyView(); };
  $("#zoom-fit").onclick = () => { state.view = { x: 40, y: 40, z: 1 }; applyView(); };
  $("#btn-clear").onclick = () => {
    if (!state.cards.length) return;
    if (!confirm("清空画布？素材库中的成片不会删除。")) return;
    state.cards = []; state.order = [];
    renderCards(); renderTimeline(); saveFree();
  };
}

/* ================= 时间线 ================= */
function renderTimeline() {
  const strip = $("#tl-strip");
  const clips = state.order.map(cardById).filter((c) => c && c.outputs?.length && !isImageFile(c.outputs[0].filename));
  strip.innerHTML = "";
  if (!clips.length) {
    strip.innerHTML = `<div class="tl-empty">还没有加入时间线的成片。生成后点卡片上的 ☰ 加入。</div>`;
    $("#tl-total").textContent = "0 个镜头 · 0.0s";
    return;
  }
  let total = 0;
  clips.forEach((c, i) => {
    total += (c.params.length || 0) / FPS;
    const el = document.createElement("div");
    el.className = "tl-item";
    el.innerHTML = `<video src="${outputUrl(c.outputs[0])}" muted preload="metadata"></video>
      <span class="idx">${i + 1}</span>
      <span class="dur">${((c.params.length || 0) / FPS).toFixed(1)}s</span>`;
    el.onmouseenter = () => el.querySelector("video").play().catch(() => {});
    el.onmouseleave = () => { const v = el.querySelector("video"); v.pause(); v.currentTime = 0; };
    el.onclick = () => {
      state.view.x = 200 - c.x * state.view.z;
      state.view.y = 140 - c.y * state.view.z;
      applyView();
      const card = $(`[data-id="${c.id}"]`);
      card?.animate([{ boxShadow: "0 0 0 0 rgba(255,92,53,.8)" }, { boxShadow: "0 0 0 8px rgba(255,92,53,0)" }], { duration: 700 });
    };
    strip.appendChild(el);
  });
  $("#tl-total").textContent = `${clips.length} 个镜头 · ${total.toFixed(1)}s`;
}

/* ================= 素材库 / 播放器 ================= */
function openPlayer(it) {
  const modal = $("#player-modal");
  const v = $("#player-video");
  const img = $("#player-img");
  const isImg = isImageFile(it.filename);
  if (isImg) {
    v.pause(); v.removeAttribute("src"); v.load();
    v.style.display = "none";
    img.src = it.url; img.style.display = "";
  } else {
    img.removeAttribute("src"); img.style.display = "none";
    v.style.display = ""; v.src = it.url; v.currentTime = 0;
  }
  $("#player-title").textContent = it.meta?.prompt || it.filename;
  const p = it.meta?.params || {};
  const bits = [it.filename];
  if (it.size) bits.push(fmtSize(it.size));
  if (it.mtime) bits.push(`生成 ${fmtDateTime(it.mtime)}`);
  if (p.width && p.height) bits.push(`${p.width}×${p.height}`);
  if (p.duration) bits.push(`${Number(p.duration).toFixed(1)}s`);
  if (it.meta?.mode) bits.push(String(it.meta.mode).toUpperCase());
  if (it.meta?.project) bits.push("漫剧项目");
  $("#player-meta").textContent = bits.join(" · ");
  $("#player-open").href = it.url;
  const dl = $("#player-download");
  dl.href = it.url;
  dl.setAttribute("download", it.filename);
  modal.classList.add("open");
  if (!isImg) v.play().catch(() => {});
}

function closePlayer() {
  $("#player-modal").classList.remove("open");
  const v = $("#player-video");
  v.pause(); v.removeAttribute("src"); v.load();
  const img = $("#player-img");
  img.removeAttribute("src"); img.style.display = "none";
}

function assetCardModel(it) {
  return {
    id: "g-" + it.filename,
    prompt: it.meta?.prompt || it.filename,
    mode: it.meta?.mode || "t2v",
    engine: it.meta?.engine,
    params: it.meta?.params || { width: 1344, height: 768, length: 124 },
    status: "done",
    outputs: [{ filename: it.filename, subfolder: it.subfolder, type: "output" }],
    created: it.mtime,
  };
}
function addAssetToCanvas(it) {
  const card = assetCardModel(it);
  if (!cardById(card.id)) { addCard(card); state.order.push(card.id); renderTimeline(); }
  toast("已放到画布");
}

function askName(defaultValue) {
  return new Promise((resolve) => {
    const modal = $("#rename-modal");
    const input = $("#rename-input");
    input.value = defaultValue;
    modal.classList.add("open");
    setTimeout(() => { input.focus(); input.select(); }, 30);
    const finish = (val) => {
      modal.classList.remove("open");
      $("#rename-ok").onclick = null;
      $("#rename-cancel").onclick = null;
      input.onkeydown = null;
      resolve(val);
    };
    $("#rename-ok").onclick = () => finish(input.value);
    $("#rename-cancel").onclick = () => finish(null);
    input.onkeydown = (e) => {
      if (e.key === "Enter") finish(input.value);
      if (e.key === "Escape") finish(null);
    };
  });
}

async function renameAsset(it) {
  const dot = it.filename.lastIndexOf(".");
  const base = dot > 0 ? it.filename.slice(0, dot) : it.filename;
  const name = await askName(base);
  if (name === null) return;
  const trimmed = name.trim();
  if (!trimmed || trimmed === base) return;
  const r = await fetch("/api/gallery/rename", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ filename: it.filename, subfolder: it.subfolder, new_name: trimmed }),
  });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) return toast(d.detail || "重命名失败", true);
  toast("已重命名为 " + d.filename);
  renderLibrary(); syncJobs();
}

async function deleteAsset(it) {
  if (!confirm(`删除 ${it.filename}？此操作不可恢复。`)) return;
  const r = await fetch(`/api/gallery/file?filename=${encodeURIComponent(it.filename)}&subfolder=${encodeURIComponent(it.subfolder || "")}`, { method: "DELETE" });
  if (!r.ok) return toast("删除失败", true);
  toast("已删除");
  renderLibrary();
}

function libMatches(it) {
  const filter = state.libFilter;
  const img = isImageFile(it.filename);
  if (filter === "image") return img;
  if (filter === "video") return !img;
  if (filter === "workbench" || filter === "factory" || filter === "toonflow")
    return (it.source || "workbench") === filter;
  return true;
}

function fmtDateTime(ts) {
  if (!ts) return "—";
  const d = new Date(ts * 1000);
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

async function renderLibrary() {
  const grid = $("#lib-grid");
  grid.innerHTML = `<div class="g-empty">加载中…</div>`;
  let items = [];
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), 12000);
  try {
    const resp = await fetch(`/api/gallery?t=${Date.now()}`, { cache: "no-store", signal: ctrl.signal });
    items = (await resp.json()).items || [];
  } catch (e) {
    // localhost 在部分 Firefox 配置下会走到 IPv6 或旧缓存，自动切到 127.0.0.1
    if (location.hostname === "localhost") {
      location.replace(location.href.replace("localhost", "127.0.0.1"));
      return;
    }
    grid.innerHTML = `<div class="g-empty">读取素材库超时或失败，请点「刷新」重试</div>`;
    return;
  } finally {
    clearTimeout(timer);
  }
  const q = ($("#lib-search").value || "").trim().toLowerCase();
  const list = items.filter((it) => libMatches(it) && (!q ||
    it.filename.toLowerCase().includes(q) ||
    (it.shot || "").toLowerCase().includes(q) ||
    (it.meta?.prompt || "").toLowerCase().includes(q)));
  $("#lib-count").textContent = `${list.length} / ${items.length}`;
  if (!list.length) { grid.innerHTML = `<div class="g-empty">没有匹配的素材</div>`; return; }
  grid.innerHTML = "";
  // 首屏只渲染前 240 条，避免几千个卡片一次插入导致卡顿；用搜索/筛选继续缩小
  const LIB_LIMIT = 240;
  list.slice(0, LIB_LIMIT).forEach((it) => {
    const el = document.createElement("div");
    el.className = "lib-card";
    const isLocal = (it.source || "workbench") === "workbench";
    const engine = isLocal
      ? ((ENGINES[it.meta?.engine] || {}).label || "—")
      : (it.source_label || "—");
    const isImg = isImageFile(it.filename);
    const thumb = isImg
      ? `<img src="${it.url}" alt="" loading="lazy">`
      : `<div class="lib-thumb"><img src="${it.thumb || it.url}" alt="" loading="lazy"><span class="lib-play">▶</span></div>`;
    const toVideo = (isLocal && isImg) ? `<button data-act="toVideo">转视频</button>` : "";
    const mangaTag = (it.subfolder || "").startsWith("manga/") ? `<span class="lib-tag">漫剧</span>` : "";
    const shotTag = it.shot ? `<span class="lib-tag shot">${it.shot}</span>` : "";
    const srcTag = `<span class="lib-tag src">${esc(it.source_label || "工作台")}</span>`;
    const manageBtns = isLocal
      ? `<button data-act="rename">重命名</button><button data-act="add">加入画布</button>`
      : "";
    const deleteBtn = isLocal ? `<button data-act="delete" class="danger">删除</button>` : "";
    el.innerHTML = `${thumb}
      <div class="lib-body">
        <div class="lib-name">${srcTag}${shotTag}${esc(it.filename)}${mangaTag}</div>
        <div class="lib-sub">${engine}${isLocal && it.meta?.mode ? " · " + String(it.meta.mode).toUpperCase() : ""} · ${fmtSize(it.size)}</div>
        <div class="lib-time">生成于 ${fmtDateTime(it.mtime)}</div>
        <div class="lib-actions">
          <button data-act="preview">预览</button>
          ${manageBtns}
          ${toVideo}
          <a data-act="open" href="${it.url}" target="_blank" rel="noopener">打开</a>
          <a data-act="download" href="${it.url}${it.url.includes("?") ? "&" : "?"}download=1" download="${esc(it.filename)}">下载</a>
          ${deleteBtn}
        </div>
      </div>`;
    const media = el.querySelector(".lib-thumb, img");
    media.onclick = () => openPlayer(it);
    const bindAct = (sel, fn) => {
      const node = el.querySelector(sel);
      if (node) node.onclick = fn;
    };
    bindAct('[data-act="preview"]', () => openPlayer(it));
    bindAct('[data-act="rename"]', () => renameAsset(it));
    bindAct('[data-act="add"]', () => addAssetToCanvas(it));
    bindAct('[data-act="delete"]', () => deleteAsset(it));
    if (isLocal && isImg) bindAct('[data-act="toVideo"]', () => openPipeline(assetCardModel(it)));
    grid.appendChild(el);
  });
  if (list.length > LIB_LIMIT) {
    const more = document.createElement("div");
    more.className = "g-empty";
    more.style.gridColumn = "1 / -1";
    more.textContent = `共 ${list.length} 条，已显示前 ${LIB_LIMIT} 条；用搜索或左侧筛选缩小范围`;
    grid.appendChild(more);
  }
}

/* ================= 任务页 ================= */
async function renderJobs() {
  const list = $("#jobs-list");
  let jobsArr = [];
  try {
    jobsArr = ((await (await fetch("/api/jobs")).json()).jobs || []).slice()
      .sort((a, b) => (b.created || 0) - (a.created || 0));
  } catch (e) {
    list.innerHTML = `<div class="g-empty">读取任务失败</div>`;
    return;
  }
  $("#jobs-count").textContent = `${jobsArr.length} 个`;
  if (!jobsArr.length) { list.innerHTML = `<div class="g-empty">还没有任务</div>`; return; }
  list.innerHTML = "";
  jobsArr.slice(0, 120).forEach((j) => {
    const row = document.createElement("div");
    row.className = "job-row";
    const st = j.status || "queued";
    const out = (j.outputs || [])[0];
    const created = fmtDateTime(j.created);
    const finished = j.finished ? fmtDateTime(j.finished) : "";
    const timeHtml = `${created === "—" ? "—" : created.slice(0, 10)}${created !== "—" ? `<br>${created.slice(11)}` : ""}${finished ? `<br><span class="j-fin">完成 ${finished.slice(11)}</span>` : ""}`;
    const engLabel = j.engine === "pipeline" ? "流水线"
      : ((ENGINES[j.engine] || {}).label || (j.engine || "—"));
    const projTag = j.project ? `<span class="job-tag">漫剧</span>` : "";
    row.innerHTML = `<div class="j-meta" title="${created}${finished ? " / 完成 " + finished : ""}">${timeHtml}</div>
      <div class="j-prompt">${esc(j.prompt || "(无提示词)")}</div>
      <div><span class="badge-engine">${esc(engLabel)}</span>${projTag}
        <span class="j-meta"> ${String(j.mode || "").toUpperCase()}</span></div>
      <div class="j-status ${st}">${st === "running" && j.progress ? `${j.progress.value || 0}/${j.progress.max || 0}` : st}</div>
      <div class="j-link">${out ? "预览" : ""}</div>`;
    if (out) {
      row.querySelector(".j-link").onclick = () => openPlayer({
        filename: out.filename, subfolder: out.subfolder || "", size: 0,
        url: mediaUrl(out), meta: { prompt: j.prompt, mode: j.mode, engine: j.engine, params: j.params },
      });
    }
    list.appendChild(row);
  });
}

/* ================= 任务同步 / WS ================= */
async function syncJobs() {
  try {
    const d = await (await fetch("/api/jobs")).json();
    for (const j of d.jobs) {
      const c = cardById(j.id);
      if (!c) continue;
      let changed = false;
      if (c.status !== j.status) { c.status = j.status; changed = true; }
      if (j.outputs?.length && !c.outputs?.length) { c.outputs = j.outputs; changed = true; }
      if (j.progress) { c.progress = j.progress; changed = true; }
      if (changed) { renderCards(); saveFree(); }
    }
  } catch (e) { /* ignore */ }
}

let ws;
function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  ws = new WebSocket(`${proto}://${location.host}/ws`);
  ws.onmessage = (ev) => {
    let m; try { m = JSON.parse(ev.data); } catch { return; }
    if (m.type === "progress" && m.prompt_id) {
      const c = cardById(m.prompt_id);
      if (c) { c.status = "running"; c.progress = { value: m.value, max: m.max }; renderCards(); }
    } else if (m.type === "resident") {
      setResident(m.engine || null);
    } else if (m.type === "job" && m.job) {
      const c = cardById(m.job.id);
      if (c) {
        Object.assign(c, { status: m.job.status, outputs: m.job.outputs || c.outputs, progress: m.job.progress || c.progress });
        renderCards(); saveFree();
        if (c.outputs?.length && document.body.dataset.view === "library") renderLibrary();
      }
    } else if (m.type === "project") {
      onProjectEvent(m);
    }
  };
  ws.onclose = () => setTimeout(connectWS, 3000);
}

async function pollHealth() {
  try {
    const d = await (await fetch("/api/health")).json();
    const chip = $("#chip-comfy");
    chip.className = "chip " + (d.comfy ? "on" : "off");
    chip.innerHTML = `<i class="dot"></i>${d.comfy ? "ComfyUI 在线" : "ComfyUI 离线"}`;
    const q = d.queue || {};
    $("#chip-queue").textContent = d.llm_busy ? "文本模型运行中" : `队列 ${(q.running || 0) + (q.pending || 0)}`;
    const dev = (d.stats?.devices || [])[0];
    if (dev) {
      const free = (dev.vram_free ?? 0) / 1e9, total = (dev.vram_total ?? 0) / 1e9;
      $("#chip-gpu").textContent = `${dev.name?.replace("NVIDIA ", "") || "GPU"} · ${free.toFixed(0)}/${total.toFixed(0)}G`;
    }
  } catch (e) {
    $("#chip-comfy").className = "chip off";
    $("#chip-comfy").innerHTML = `<i class="dot"></i>ComfyUI 离线`;
  }
}

/* ================= 图 → 视频流水线 ================= */
const pipe = { seed: -1 };

function fillPipeRatios(engine, selected) {
  const list = (ENGINES[engine] || ENGINES.flux3).ratios;
  const sel = $("#pipe-image-ratio");
  sel.innerHTML = list.map(([v, l]) => `<option value="${v}">${l} · ${v.replace("x", " × ")}</option>`).join("");
  if (selected && list.some(([v]) => v === selected)) sel.value = selected;
}
function fillPipeDurations(engine) {
  const list = engine === "ltx" ? [5, 8, 10] : [5, 8, 10, 15];
  const sel = $("#pipe-duration");
  sel.innerHTML = list.map((d) => `<option value="${d}">${d}s</option>`).join("");
  sel.value = String(list.includes(Number(state.duration)) ? Number(state.duration) : 5);
}

function openPipeline(prefill = null) {
  let imgEngine = "flux3";
  if (prefill && isImageEngine(prefill.engine)) imgEngine = prefill.engine;
  else if (isImageEngine(state.engine)) imgEngine = state.engine;
  $("#pipe-image-engine").value = imgEngine;
  fillPipeRatios(imgEngine, prefill ? `${prefill.params?.width}x${prefill.params?.height}` : null);
  const vidEngine = isImageEngine(state.engine) ? "h3" : (state.engine in ENGINES ? state.engine : "h3");
  $("#pipe-video-engine").value = vidEngine;
  fillPipeDurations(vidEngine);
  const basePrompt = prefill?.prompt || state.prompt || "";
  $("#pipe-image-prompt").value = basePrompt;
  $("#pipe-video-prompt").value = basePrompt;
  $("#pipe-image-hint").textContent = prefill ? "沿用原图种子，可复现同一张图" : "";
  pipe.seed = prefill?.params?.seed ?? -1;
  $("#pipe-modal").classList.add("open");
}

async function submitPipeline() {
  const imgEngine = $("#pipe-image-engine").value;
  const vidEngine = $("#pipe-video-engine").value;
  const imgPrompt = $("#pipe-image-prompt").value.trim();
  const vidPrompt = $("#pipe-video-prompt").value.trim() || imgPrompt;
  if (!imgPrompt) return toast("生图提示词不能为空", true);
  const [iw, ih] = $("#pipe-image-ratio").value.split("x").map(Number);
  const imgLabel = ((ENGINES[imgEngine].ratios.find(([v]) => v === `${iw}x${ih}`)) || [null, "16:9"])[1];
  const vm = ENGINES[vidEngine] || ENGINES.h3;
  const vratio = (vm.ratios.find(([, l]) => l === imgLabel) || vm.ratios[0])[0];
  const [vw, vh] = vratio.split("x").map(Number);
  const duration = Number($("#pipe-duration").value) || 5;
  const payload = {
    image: { engine: imgEngine, prompt: imgPrompt, width: iw, height: ih,
             steps: (ENGINES[imgEngine] || {}).defaultSteps || 15, seed: pipe.seed },
    video: { engine: vidEngine, mode: "i2v", prompt: vidPrompt, width: vw, height: vh,
             duration, steps: 20, seed: -1, turbo: false,
             sparse_tau: vm.sparse ? 1.3 : null },
  };
  const btn = $("#pipe-ok");
  btn.disabled = true;
  try {
    const r = await fetch("/api/pipeline", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "提交失败");
    $("#pipe-modal").classList.remove("open");
    toast("流水线已启动：先生图，完成后自动卸载并装载视频模型");
    watchPipeline(d.pipeline_id);
  } catch (e) {
    toast(String(e.message || e), true);
  } finally {
    btn.disabled = false;
  }
}

function watchPipeline(taskId, tries = 0) {
  fetch("/api/jobs").then((r) => r.json()).then(({ jobs }) => {
    const failed = jobs.find((j) => j.id === `pipe-${taskId}`);
    if (failed) {
      toast("流水线失败：" + (failed.error || "未知错误"), true);
      setPage("jobs");
      return;
    }
    const mine = jobs.filter((j) => j.pipeline === taskId);
    for (const j of mine) {
      if (!cardById(j.id)) {
        addCard({
          id: j.id, prompt: j.prompt, mode: j.mode, engine: j.engine,
          params: j.params || {}, turbo: false, status: j.status,
          outputs: j.outputs || [], progress: j.progress, created: j.created,
        });
      }
    }
    const vid = mine.find((j) => !isImageEngine(j.engine));
    if (vid && (vid.status === "done" || vid.status === "error")) {
      if (vid.status === "done") toast("流水线完成");
      return;
    }
    if (tries < 720) setTimeout(() => watchPipeline(taskId, tries + 1), 5000);
  }).catch(() => {
    if (tries < 720) setTimeout(() => watchPipeline(taskId, tries + 1), 5000);
  });
}

/* ================= 漫剧工坊 ================= */
const KIND_SINGULAR = { characters: "character", props: "prop", locations: "location", shots: "shot" };
const KIND_TITLE = { characters: "人物设定", props: "道具设定", locations: "场景设定" };
const KIND_ADD = { characters: "添加人物", props: "添加道具", locations: "添加场景" };
const KIND_EMPTY = {
  characters: "还没有人物。用「AI 拆分」从剧本提取，或手动添加。",
  props: "还没有道具。用「AI 拆分」从剧本提取，或手动添加。",
  locations: "还没有场景。用「AI 拆分」从剧本提取，或手动添加。",
};
const TASK_LABEL = {
  setup: "批量设定图", characters: "批量人物图", props: "批量道具图",
  locations: "批量场景图", storyboard: "批量分镜图", videos: "批量分镜视频",
  full: "一键全流程", single: "单条生成", split: "AI 拆分剧本",
};

const mg = {
  projects: [], project: null, tab: "script", task: null,
  saveTimer: null, dirty: false, pollTimer: null, polling: false,
};

function isEditingMg() {
  const el = document.activeElement;
  return !!(el && el.closest && el.closest("#manga-workspace") && /INPUT|TEXTAREA|SELECT/.test(el.tagName));
}

function setIfIdle(sel, value) {
  const el = $(sel);
  if (el && document.activeElement !== el) el.value = value;
}

/* ================= 画面风格 LoRA ================= */
let STYLE_OPTIONS = [];

async function loadStyles() {
  try {
    // 相对路径：页面既可能挂在 /gw/ 下，也可能直接根路径打开
    const d = await (await fetch("api/styles")).json();
    STYLE_OPTIONS = d.styles || [];
  } catch (e) {
    STYLE_OPTIONS = [];
  }
  fillStyleSelects();
  syncControls();
}

function fillStyleSelects() {
  const html = STYLE_OPTIONS
    .map((s) => `<option value="${esc(s.id)}" title="${esc(s.hint || "")}">${esc(s.label)}</option>`)
    .join("");
  for (const sel of [$("#style-lora"), $("#mg-style-lora")]) {
    if (!sel) continue;
    const cur = sel.value;
    sel.innerHTML = html || `<option value="none">默认</option>`;
    // 保留已有选择（项目设置可能已回填），无效值才回落 none
    sel.value = cur && STYLE_OPTIONS.some((s) => s.id === cur) ? cur : "none";
    if (!STYLE_OPTIONS.length) sel.value = "none";
  }
}

function buildMangaSelects() {
  $("#mg-image-engine").innerHTML = IMAGE_ENGINES
    .map((e) => `<option value="${e}">${ENGINES[e].label}</option>`).join("");
  $("#mg-video-engine").innerHTML = VIDEO_ENGINES
    .map((e) => `<option value="${e}">${ENGINES[e].label}</option>`).join("");
}

async function loadProjects(selectId) {
  let d = { projects: [] };
  try { d = await (await fetch("/api/projects")).json(); } catch (e) { /* ignore */ }
  mg.projects = d.projects || [];
  const sel = $("#mg-project");
  if (!mg.projects.length) {
    sel.innerHTML = `<option value="">暂无项目</option>`;
    mg.project = null;
    renderManga();
    return;
  }
  sel.innerHTML = mg.projects.map((p) =>
    `<option value="${p.id}">${esc(p.title)} · ${p.counts.shots} 镜</option>`).join("");
  let target = selectId || localStorage.getItem("mg-project") || mg.projects[0].id;
  if (!mg.projects.some((p) => p.id === target)) target = mg.projects[0].id;
  sel.value = target;
  await selectProject(target);
}

async function selectProject(id) {
  if (!id) return;
  try {
    const r = await fetch(`/api/projects/${id}`);
    if (!r.ok) throw new Error("读取项目失败");
    mg.project = await r.json();
    if (!mg.project.settings) mg.project.settings = {};
    localStorage.setItem("mg-project", id);
    let t = null;
    try { t = (await (await fetch(`/api/projects/${id}/batch`)).json()).task; } catch (e) { /* ignore */ }
    mg.task = (t && t.project_id === id) ? t : null;
    mg.tab = mg.tab || "script";
    syncMgSide();
    renderManga();
    if (mg.task && mg.task.status === "running") startMgPolling();
  } catch (e) {
    toast(e.message || "读取项目失败", true);
  }
}

function syncMgSide() {
  const p = mg.project;
  const running = !!(mg.task && mg.task.status === "running");
  const disabled = !p || running;
  if (p) {
    setIfIdle("#mg-title", p.title || "");
    setIfIdle("#mg-style", p.style || "");
    const s = p.settings || {};
    const img = IMAGE_ENGINES.includes(s.image_engine) ? s.image_engine : "flux3";
    const vid = VIDEO_ENGINES.includes(s.video_engine) ? s.video_engine : "h3";
    if (document.activeElement !== $("#mg-image-engine")) $("#mg-image-engine").value = img;
    if (document.activeElement !== $("#mg-video-engine")) $("#mg-video-engine").value = vid;
    if (document.activeElement !== $("#mg-aspect")) $("#mg-aspect").value = s.aspect || "16:9";
    if (document.activeElement !== $("#mg-duration")) $("#mg-duration").value = String(s.duration || 5);
    if (document.activeElement !== $("#mg-style-lora")) $("#mg-style-lora").value = s.style_lora || "none";
  }
  ["mg-gen-setup", "mg-gen-storyboard", "mg-gen-videos", "mg-gen-full"].forEach((id) => {
    const b = $("#" + id);
    if (b) b.disabled = disabled;
  });
}

function renderManga() {
  const p = mg.project;
  syncMgSide();
  renderTask();
  $$("#mg-tabs button").forEach((b) => b.classList.toggle("active", b.dataset.tab === mg.tab));
  if (!p) {
    $("#cnt-script").textContent = "";
    for (const k of ["characters", "props", "locations", "shots", "videos"]) $("#cnt-" + k).textContent = "";
    $("#mg-status").textContent = "";
    $("#mg-body").innerHTML = `<div class="empty-state"><b>◈</b>
      还没有漫剧项目。<br>点击左侧「＋」创建第一个项目，然后写剧本、拆分设定、批量生成分镜与成片。
      <div style="margin-top:16px"><button class="btn" id="mg-empty-new">＋ 新建项目</button></div></div>`;
    $("#mg-empty-new").onclick = createProject;
    return;
  }
  const sc = (p.script?.scenes || []).length;
  const imgs = ["characters", "props", "locations", "shots"]
    .reduce((n, k) => n + (p[k] || []).filter((x) => x.image).length, 0);
  const vids = (p.shots || []).filter((x) => x.video).length;
  $("#cnt-script").textContent = sc || "";
  $("#cnt-characters").textContent = (p.characters || []).length || "";
  $("#cnt-props").textContent = (p.props || []).length || "";
  $("#cnt-locations").textContent = (p.locations || []).length || "";
  $("#cnt-shots").textContent = (p.shots || []).length || "";
  $("#cnt-videos").textContent = vids || "";
  $("#mg-status").textContent = `${p.shots?.length || 0} 镜 · 已出图 ${imgs} · 已出片 ${vids}`;
  renderMgBody();
}

function renderTask() {
  const box = $("#mg-task");
  if (!mg.task) {
    box.innerHTML = `<div class="mg-task-idle">尚未运行批量任务</div>`;
    return;
  }
  const t = mg.task;
  const total = t.total || 0;
  const done = t.done || 0;
  const pct = t.status === "done" ? 100 : (total ? Math.round((done / total) * 100) : 0);
  const label = TASK_LABEL[t.stage] || t.stage || "任务";
  const stateText = t.status === "running" ? "运行中" : t.status === "error" ? "失败" : t.status === "cancelled" ? "已取消" : "已完成";
  box.innerHTML = `
    <div class="mg-task-top"><b>${esc(label)} · ${stateText}</b><span class="pct">${done}/${total}</span></div>
    <div class="progress"><i style="width:${pct}%"></i></div>
    <div class="mg-task-current">${esc(t.current || "")}</div>
    ${t.error ? `<div class="mg-task-error">${esc(t.error)}</div>` : ""}
    ${t.status === "running" ? `<div class="mg-task-actions"><button id="mg-task-cancel">取消后续</button></div>` : ""}`;
  const c = $("#mg-task-cancel");
  if (c) c.onclick = cancelTask;
}

function scheduleSave() {
  if (!mg.project) return;
  mg.dirty = true;
  clearTimeout(mg.saveTimer);
  mg.saveTimer = setTimeout(saveProject, 800);
}

function mgSettings() {
  const p = mg.project || {};
  const img = $("#mg-image-engine").value || "flux3";
  const vid = $("#mg-video-engine").value || "h3";
  const aspect = $("#mg-aspect").value || "16:9";
  return {
    image_engine: img, video_engine: vid, aspect,
    image_ratio: ratioFor(img, aspect),
    video_ratio: ratioFor(vid, aspect),
    duration: Number($("#mg-duration").value) || 5,
    steps: (p.settings && p.settings.steps) || 20,
    style_lora: $("#mg-style-lora").value || "none",
  };
}

async function saveProject() {
  if (!mg.project) return;
  const p = mg.project;
  const payload = {
    title: $("#mg-title").value.trim() || "未命名漫剧",
    style: $("#mg-style").value,
    settings: mgSettings(),
    script: p.script,
    characters: p.characters, props: p.props, locations: p.locations, shots: p.shots,
  };
  try {
    const r = await fetch(`/api/projects/${p.id}`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || "保存失败");
    mg.dirty = false;
    if (p.title !== payload.title) p.title = payload.title;
    p.settings = Object.assign({}, p.settings, payload.settings);
  } catch (e) {
    toast(e.message || "保存失败", true);
  }
}

async function flushSave() {
  clearTimeout(mg.saveTimer);
  if (mg.dirty) await saveProject();
}

async function createProject() {
  try {
    const r = await fetch("/api/projects", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title: "未命名漫剧" }),
    });
    const p = await r.json();
    if (!r.ok) throw new Error(p.detail || "创建失败");
    await loadProjects(p.id);
    toast("已创建项目，先写剧本或添加设定");
  } catch (e) {
    toast(e.message || "创建失败", true);
  }
}

async function deleteProject() {
  if (!mg.project) return;
  if (!confirm(`删除项目「${mg.project.title}」？已生成的素材文件仍保留在素材库。`)) return;
  const id = mg.project.id;
  const r = await fetch(`/api/projects/${id}`, { method: "DELETE" });
  if (!r.ok) return toast("删除失败", true);
  mg.project = null; mg.task = null;
  localStorage.removeItem("mg-project");
  await loadProjects();
  toast("已删除项目");
}

async function startBatch(stage) {
  if (!mg.project) return toast("先新建项目", true);
  const p = mg.project;
  if ((stage === "setup" || stage === "characters" || stage === "props" || stage === "locations")
      && !(p.characters?.length || p.props?.length || p.locations?.length)) {
    return toast("先添加或拆分出人物、道具、场景", true);
  }
  if ((stage === "storyboard" || stage === "videos") && !p.shots?.length) {
    return toast("还没有分镜，先在剧本页生成分镜", true);
  }
  await flushSave();
  const body = Object.assign({ stage }, mgSettings());
  try {
    const r = await fetch(`/api/projects/${p.id}/batch`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "启动失败");
    mg.task = d.task;
    renderTask();
    syncMgSide();
    startMgPolling();
    toast("批量任务已启动，严格串行执行");
  } catch (e) {
    toast(e.message || "启动失败", true);
  }
}

async function generateItem(kindPlural, id, media) {
  if (!mg.project) return;
  await flushSave();
  const kind = KIND_SINGULAR[kindPlural];
  try {
    const r = await fetch(`/api/projects/${mg.project.id}/items/${kind}/${id}/generate`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(Object.assign({ media }, mgSettings())),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "启动失败");
    mg.task = d.task;
    renderTask();
    syncMgSide();
    startMgPolling();
  } catch (e) {
    toast(e.message || "启动失败", true);
  }
}

async function cancelTask() {
  if (!mg.project) return;
  try {
    await fetch(`/api/projects/${mg.project.id}/batch/cancel`, { method: "POST" });
    toast("已请求取消，当前条目结束后停止");
  } catch (e) { /* ignore */ }
}

function startMgPolling() {
  if (mg.pollTimer) return;
  mg.pollTimer = setInterval(pollMg, 2500);
}

function stopMgPolling() {
  if (mg.pollTimer) { clearInterval(mg.pollTimer); mg.pollTimer = null; }
}

async function pollMg() {
  if (!mg.project || mg.polling) return;
  if (document.body.dataset.view !== "canvas" || document.body.dataset.cmode !== "manga") return;
  mg.polling = true;
  const pid = mg.project.id;
  try {
    const [pr, tr] = await Promise.all([
      fetch(`/api/projects/${pid}`),
      fetch(`/api/projects/${pid}/batch`),
    ]);
    if (!pr.ok) return;
    const fresh = await pr.json();
    const task = (await tr.json()).task;
    if (!mg.project || mg.project.id !== pid) return;
    mg.task = (task && task.project_id === pid) ? task : null;
    renderTask();
    if (!isEditingMg()) {
      mg.project = fresh;
      renderManga();
    }
    if (!mg.task || mg.task.status !== "running") {
      stopMgPolling();
      if (!isEditingMg()) await loadProjects(pid);
    }
  } catch (e) { /* ignore */ }
  finally {
    mg.polling = false;
  }
}

function onProjectEvent(m) {
  if (!mg.project || m.project_id !== mg.project.id) return;
  if (m.task && m.task.project_id === mg.project.id) mg.task = m.task;
  if (m.project && !isEditingMg()) {
    mg.project = m.project;
    renderManga();
  } else {
    renderTask();
  }
  if (!m.task || m.task.status !== "running") {
    stopMgPolling();
    loadProjects(m.project_id);
  } else {
    startMgPolling();
  }
}

async function aiSplit() {
  if (!mg.project) return toast("先新建项目", true);
  const raw = ($("#mg-raw")?.value || mg.project.script?.raw || "").trim();
  if (!raw) return toast("先写剧本正文", true);
  mg.project.script.raw = raw;
  await flushSave();
  const ok = await askConfirm(
    "AI 拆分剧本？",
    "将使用本机常驻的 Qwen3.6-35B-A3B 文本模型拆分剧本；文本模型保持常驻，不会停止，也不影响已生成的图片和视频。"
  );
  if (!ok) return;
  const btn = $("#mg-split");
  if (btn) btn.disabled = true;
  mg.task = { project_id: mg.project.id, stage: "split", status: "running", total: 1, done: 0, current: "调用本地文本模型…" };
  renderTask();
  toast("AI 拆分中，文本模型常驻，首次调用需要几分钟…");
  try {
    const r = await fetch(`/api/projects/${mg.project.id}/split`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text: raw }),
    });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || "拆分失败");
    mg.project = d.project;
    mg.task = null;
    renderManga();
    toast("拆分完成，已生成人物 / 道具 / 场景 / 分镜");
  } catch (e) {
    toast(e.message || "拆分失败", true);
    mg.task = null;
    renderTask();
    renderManga();
  } finally {
    if (btn) btn.disabled = false;
  }
}

/* ---------- 漫剧渲染 ---------- */
function renderMgBody() {
  const p = mg.project;
  if (!p) return;
  const body = $("#mg-body");
  if (mg.tab === "script") body.innerHTML = viewScript(p);
  else if (mg.tab === "characters" || mg.tab === "props" || mg.tab === "locations") body.innerHTML = viewAssets(p, mg.tab);
  else if (mg.tab === "shots") body.innerHTML = viewShots(p);
  else if (mg.tab === "videos") body.innerHTML = viewVideos(p);
  else body.innerHTML = "";
}

function viewScript(p) {
  const sc = p.script || {};
  const scenes = sc.scenes || [];
  const raw = sc.raw || "";
  return `<div class="mg-section">
    <div class="mg-toolbar">
      <h3>剧本</h3>
      <span class="hint">先写正文，AI 拆分会生成人物 / 道具 / 场景 / 分镜；也可手工编辑场次</span>
      <button class="accent" id="mg-split">AI 拆分</button>
      <button id="mg-scenes-to-shots">按场次生成分镜</button>
    </div>
    <div class="script-layout">
      <div class="script-col">
        <div class="panel-box">
          <div class="box-title"><b>剧本正文</b><span class="hint">${raw.length} 字</span></div>
          <textarea id="mg-raw" rows="18" placeholder="在这里写完整剧本：场次、人物、动作、对白。AI 拆分需要足够的信息量。">${esc(raw)}</textarea>
        </div>
        <div class="panel-box">
          <div class="box-title"><b>一句话梗概</b></div>
          <textarea id="mg-logline" rows="2" placeholder="故事核心">${esc(sc.logline || "")}</textarea>
        </div>
      </div>
      <div class="script-col">
        <div class="panel-box">
          <div class="box-title"><b>场次</b><span class="hint">${scenes.length} 场</span>
            <button class="mini" id="mg-add-scene" title="添加场次">＋</button></div>
          <div class="scene-list">
            ${scenes.length ? scenes.map((s, i) => `
              <div class="scene-card" data-scene-id="${s.id}">
                <div class="scene-card-head">
                  <span class="scene-no">${i + 1}</span>
                  <input data-field="title" value="${esc(s.title || "")}" placeholder="场次标题">
                  <button class="mini scene-del danger" data-act="del-scene" title="删除场次">✕</button>
                </div>
                <div class="row">
                  <input data-field="location" value="${esc(s.location || "")}" placeholder="地点">
                  <input data-field="time" value="${esc(s.time || "")}" placeholder="时间 / 光线">
                </div>
                <textarea data-field="summary" rows="3" placeholder="本场剧情梗概">${esc(s.summary || "")}</textarea>
                <textarea data-field="dialogue" rows="2" placeholder="关键对白">${esc(s.dialogue || "")}</textarea>
              </div>`).join("") : `<div class="empty-state" style="padding:26px 12px">还没有场次。AI 拆分或点右上角 ＋ 手工添加。</div>`}
          </div>
        </div>
      </div>
    </div>
  </div>`;
}

function assetCardHtml(kind, it) {
  const img = it.image;
  const st = it.status || "idle";
  const stateText = st === "done" ? "已完成" : st === "error" ? "失败" : st === "running" ? "生成中" : "未生成";
  const thumb = img
    ? `<img src="${mediaUrl(img)}" alt="">`
    : `<div class="empty"><b>◌</b><span>未生成</span></div>`;
  return `<div class="asset-card" data-kind="${kind}" data-id="${it.id}">
    <div class="asset-thumb">
      <span class="state ${st}">${stateText}</span>
      ${thumb}
      <div class="thumb-acts">
        <button data-act="gen-image">生成</button>
        <button data-act="upload">上传</button>
      </div>
    </div>
    <div class="asset-body">
      <input data-field="name" value="${esc(it.name || "")}" placeholder="名称">
      <textarea data-field="desc" rows="2" placeholder="外观 / 设定描述">${esc(it.desc || "")}</textarea>
      <textarea data-field="prompt" rows="2" placeholder="生图提示词（留空自动拼接统一风格）">${esc(it.prompt || "")}</textarea>
      ${it.error ? `<div class="asset-error">${esc(it.error)}</div>` : ""}
      <div class="asset-foot">
        <button data-act="gen-image">重新生成</button>
        <button data-act="preview">预览</button>
        <button data-act="del" class="danger">删除</button>
      </div>
    </div>
  </div>`;
}

function viewAssets(p, kind) {
  const list = p[kind] || [];
  return `<div class="mg-section">
    <div class="mg-toolbar">
      <h3>${KIND_TITLE[kind]}</h3>
      <span class="hint">${list.length} 项 · 已出图 ${list.filter((x) => x.image).length} · 统一风格会与提示词一起使用</span>
      <button id="mg-add-asset" data-kind="${kind}">＋ ${KIND_ADD[kind]}</button>
      <button class="accent" data-batch="${kind}">批量生成${KIND_TITLE[kind]}</button>
    </div>
    ${list.length ? `<div class="asset-grid">${list.map((it) => assetCardHtml(kind, it)).join("")}</div>`
      : `<div class="empty-state"><b>◌</b>${KIND_EMPTY[kind]}</div>`}
  </div>`;
}

function viewShots(p) {
  const shots = p.shots || [];
  return `<div class="mg-section">
    <div class="mg-toolbar">
      <h3>分镜</h3>
      <span class="hint">${shots.length} 镜 · 分镜图 ${shots.filter((x) => x.image).length} · 视频 ${shots.filter((x) => x.video).length}</span>
      <button id="mg-add-shot">＋ 添加镜头</button>
      <button class="accent" data-batch="storyboard">批量生成分镜图</button>
      <button data-batch="videos">批量生成视频</button>
    </div>
    ${shots.length ? `<div class="shot-list">${shots.map((s, i) => `
      <div class="shot-row" data-id="${s.id}">
        <div class="shot-index">
          <b>${String(s.index || i + 1).padStart(2, "0")}</b>
          <span>${Number(s.duration || 5).toFixed(0)}s</span>
        </div>
        <div class="shot-fields">
          <input data-field="title" value="${esc(s.title || "")}" placeholder="镜头标题">
          <textarea data-field="desc" rows="3" placeholder="画面内容与动作">${esc(s.desc || "")}</textarea>
          <div class="row3">
            <input data-field="scene" value="${esc(s.scene || "")}" placeholder="场次">
            <input data-field="camera" value="${esc(s.camera || "")}" placeholder="景别 / 运镜">
            <input type="number" data-field="duration" value="${Number(s.duration || 5)}" min="1" max="15" step="1">
          </div>
          <textarea data-field="prompt" rows="2" placeholder="视频运动提示（可选，留空用画面描述 + 运镜）">${esc(s.prompt || "")}</textarea>
          ${s.error ? `<div class="asset-error">${esc(s.error)}</div>` : ""}
        </div>
        <div class="shot-media">
          <div class="shot-thumb" data-act="preview-image">
            <span class="tag">分镜图</span>
            ${s.image ? `<img src="${mediaUrl(s.image)}" alt="">` : `<div class="empty"><b>◌</b><span>无分镜图</span></div>`}
          </div>
          <div class="shot-thumb" data-act="preview-video">
            <span class="tag">视频</span>
            ${s.video ? `<video src="${mediaUrl(s.video)}" muted loop preload="metadata"></video>` : `<div class="empty"><b>▷</b><span>无视频</span></div>`}
          </div>
        </div>
        <div class="shot-ops">
          <button data-act="gen-image" class="accent">生成分镜图</button>
          <button data-act="gen-video">生成视频</button>
          <button data-act="del" class="danger">删除镜头</button>
        </div>
      </div>`).join("")}</div>`
      : `<div class="empty-state"><b>◈</b>还没有分镜。可在剧本页用「AI 拆分」或「按场次生成分镜」，也可以直接添加镜头。</div>`}
  </div>`;
}

function viewVideos(p) {
  const shots = (p.shots || []).filter((s) => s.video);
  const total = shots.reduce((n, s) => n + Number(s.duration || 5), 0);
  return `<div class="mg-section">
    <div class="mg-toolbar">
      <h3>成片</h3>
      <span class="hint">${shots.length} 个镜头 · 总时长约 ${total.toFixed(1)}s</span>
      <button id="mg-export">导出清单</button>
      <button class="accent" data-batch="videos">批量生成视频</button>
    </div>
    ${shots.length ? `<div class="video-grid">${shots.map((s) => `
      <div class="video-card" data-id="${s.id}">
        <video src="${mediaUrl(s.video)}" controls preload="metadata"></video>
        <div class="vc-body">
          <div class="vc-title">${String(s.index || "").padStart(2, "0")} · ${esc(s.title || "未命名镜头")}</div>
          <div class="vc-sub">${esc(s.scene || "—")} · ${Number(s.duration || 5).toFixed(0)}s · ${esc(s.camera || "")}</div>
          <div class="vc-prompt">${esc(s.desc || "")}</div>
          <div class="vc-actions">
            <button data-act="preview-video">预览</button>
            <a href="${mediaUrl(s.video)}" download>下载</a>
            <a href="${mediaUrl(s.video)}" target="_blank" rel="noopener">打开</a>
          </div>
        </div>
      </div>`).join("")}</div>`
      : `<div class="empty-state"><b>▷</b>还没有分镜成片。先批量生成分镜图，再批量生成视频。</div>`}
  </div>`;
}

/* ---------- 漫剧交互 ---------- */
function findMgItem(kind, id) {
  return (mg.project[kind] || []).find((x) => x.id === id);
}

function handleMgInput(e) {
  const p = mg.project;
  if (!p) return;
  const t = e.target;
  if (t.id === "mg-raw") { p.script.raw = t.value; scheduleSave(); return; }
  if (t.id === "mg-logline") { p.script.logline = t.value; scheduleSave(); return; }
  const sceneCard = t.closest(".scene-card");
  if (sceneCard) {
    const scene = (p.script.scenes || []).find((s) => s.id === sceneCard.dataset.sceneId);
    if (scene) { scene[t.dataset.field] = t.value; scheduleSave(); }
    return;
  }
  const assetCard = t.closest(".asset-card");
  if (assetCard) {
    const item = findMgItem(assetCard.dataset.kind, assetCard.dataset.id);
    if (item) { item[t.dataset.field] = t.value; scheduleSave(); }
    return;
  }
  const shotRow = t.closest(".shot-row");
  if (shotRow) {
    const shot = findMgItem("shots", shotRow.dataset.id);
    if (shot) {
      shot[t.dataset.field] = t.dataset.field === "duration" ? Number(t.value) : t.value;
      scheduleSave();
    }
  }
}

function handleMgClick(e) {
  const p = mg.project;
  if (!p) return;
  const btn = e.target.closest("button, [data-act]");
  if (!btn) return;

  if (btn.id === "mg-add-scene") {
    p.script.scenes = p.script.scenes || [];
    p.script.scenes.push({ id: uid("s"), index: p.script.scenes.length + 1, title: `第 ${p.script.scenes.length + 1} 场`, location: "", time: "", summary: "", dialogue: "" });
    scheduleSave(); renderMgBody(); return;
  }
  if (btn.id === "mg-scenes-to-shots") {
    const scenes = p.script.scenes || [];
    if (!scenes.length) return toast("先添加或拆分场次", true);
    const base = (p.shots || []).length;
    scenes.forEach((sc, i) => {
      (p.shots = p.shots || []).push({
        id: uid("k"), index: base + i + 1, scene: sc.title, title: sc.title,
        desc: sc.summary || "", camera: "中景 · 固定机位", dialogue: sc.dialogue || "",
        duration: 5, prompt: "", image: null, video: null, status: "idle",
      });
    });
    scheduleSave(); mg.tab = "shots"; renderManga(); toast(`已按 ${scenes.length} 个场次生成分镜`); return;
  }
  if (btn.id === "mg-add-asset") {
    const kind = btn.dataset.kind;
    p[kind] = p[kind] || [];
    const prefix = { characters: "c", props: "r", locations: "l" }[kind];
    p[kind].push({ id: uid(prefix), name: `新${KIND_TITLE[kind].slice(0, 2)}`, desc: "", prompt: "", status: "idle", image: null });
    scheduleSave(); renderMgBody(); return;
  }
  if (btn.id === "mg-add-shot") {
    p.shots = p.shots || [];
    p.shots.push({
      id: uid("k"), index: p.shots.length + 1, scene: "", title: `镜头 ${p.shots.length + 1}`,
      desc: "", camera: "", dialogue: "", duration: 5, prompt: "", image: null, video: null, status: "idle",
    });
    scheduleSave(); renderMgBody(); return;
  }
  if (btn.id === "mg-split") { aiSplit(); return; }
  if (btn.id === "mg-export") { exportManga(); return; }

  if (btn.dataset.batch) { startBatch(btn.dataset.batch); return; }
  if (btn.dataset.act === "del-scene") {
    p.script.scenes = (p.script.scenes || []).filter((s) => s.id !== btn.closest(".scene-card").dataset.sceneId);
    p.script.scenes.forEach((s, i) => (s.index = i + 1));
    scheduleSave(); renderMgBody(); return;
  }

  const assetCard = btn.closest(".asset-card");
  if (assetCard) {
    const kind = assetCard.dataset.kind;
    const id = assetCard.dataset.id;
    const item = findMgItem(kind, id);
    if (!item) return;
    if (btn.dataset.act === "gen-image") { generateItem(kind, id, "image"); return; }
    if (btn.dataset.act === "upload") { uploadProjectImage(kind, id); return; }
    if (btn.dataset.act === "preview") {
      if (item.image) openMediaPreview(item.image, item.name || item.prompt);
      else toast("还没有生成图片");
      return;
    }
    if (btn.dataset.act === "del") {
      p[kind] = p[kind].filter((x) => x.id !== id);
      scheduleSave(); renderManga();
      return;
    }
  }

  const shotRow = btn.closest(".shot-row");
  if (shotRow) {
    const id = shotRow.dataset.id;
    const shot = findMgItem("shots", id);
    if (!shot) return;
    if (btn.dataset.act === "gen-image") { generateItem("shots", id, "image"); return; }
    if (btn.dataset.act === "gen-video") { generateItem("shots", id, "video"); return; }
    if (btn.dataset.act === "preview-image") {
      if (shot.image) openMediaPreview(shot.image, shot.title);
      else toast("还没有分镜图");
      return;
    }
    if (btn.dataset.act === "preview-video") {
      if (shot.video) openMediaPreview(shot.video, shot.title);
      else toast("还没有视频");
      return;
    }
    if (btn.dataset.act === "del") {
      p.shots = p.shots.filter((x) => x.id !== id);
      p.shots.forEach((s, i) => (s.index = i + 1));
      scheduleSave(); renderManga();
      return;
    }
  }

  const videoCard = btn.closest(".video-card");
  if (videoCard && btn.dataset.act === "preview-video") {
    const shot = findMgItem("shots", videoCard.dataset.id);
    if (shot?.video) openMediaPreview(shot.video, shot.title);
  }
}

function openMediaPreview(m, title) {
  openPlayer({
    filename: m.filename, subfolder: m.subfolder || "", size: 0,
    url: mediaUrl(m), meta: { prompt: title || m.filename },
  });
}

function uploadProjectImage(kind, id) {
  const input = document.createElement("input");
  input.type = "file";
  input.accept = "image/*";
  input.onchange = async () => {
    const file = input.files[0];
    if (!file || !mg.project) return;
    const fd = new FormData();
    fd.append("file", file);
    fd.append("kind", KIND_SINGULAR[kind]);
    fd.append("item_id", id);
    toast("上传中…");
    try {
      const r = await fetch(`/api/projects/${mg.project.id}/upload`, { method: "POST", body: fd });
      const d = await r.json();
      if (!r.ok) throw new Error(d.detail || "上传失败");
      const item = findMgItem(kind, id);
      if (item) { item.image = d.item.image; item.status = "done"; item.error = null; }
      renderManga();
      toast("已上传");
    } catch (e) {
      toast(e.message || "上传失败", true);
    }
  };
  input.click();
}

function exportManga() {
  const p = mg.project;
  if (!p) return;
  const data = {
    title: p.title, style: p.style, exportedAt: new Date().toISOString(),
    shots: (p.shots || []).map((s) => ({
      index: s.index, title: s.title, scene: s.scene, desc: s.desc,
      camera: s.camera, dialogue: s.dialogue, duration: s.duration,
      storyboard: s.image ? mediaUrl(s.image) : null,
      video: s.video ? mediaUrl(s.video) : null,
    })),
    characters: p.characters, props: p.props, locations: p.locations,
  };
  const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `${p.title || "manga"}-${Date.now()}.json`;
  a.click();
}

/* ================= 绑定 ================= */
function syncControls() {
  $("#prompt").value = state.prompt;
  $("#seed").value = state.seed;
  $("#steps").value = state.steps;
  $("#turbo").checked = state.turbo;
  $$("#ratio-chips button").forEach((b) => b.classList.toggle("active", b.dataset.ratio === state.ratio));
  $$("#dur-chips button").forEach((b) => b.classList.toggle("active", Number(b.dataset.dur) === state.duration));
  const [w, h] = state.ratio.split("x");
  $("#res-label").textContent = `${w} × ${h}`;
  const e = ENGINES[state.engine] || ENGINES.h3;
  $("#dur-label").textContent = e.kind === "image" ? "单张图片" : `${(e.frames(state.duration) / e.fps).toFixed(1)}s · ${e.frames(state.duration)} 帧`;
  $("#prompt-count").textContent = `${state.prompt.length} 字`;
  $("#sparse").checked = state.sparse;
  const sl = $("#style-lora");
  if (sl) sl.value = state.styleLora || "none";
  applyView();
}

function bindControls() {
  $$("#mode-seg button").forEach((b) => { b.onclick = () => setMode(b.dataset.mode); });
  $("#prompt").addEventListener("input", (e) => {
    state.prompt = e.target.value;
    $("#prompt-count").textContent = `${state.prompt.length} 字`;
    saveFree();
  });
  $("#sparse").addEventListener("change", (e) => { state.sparse = e.target.checked; saveFree(); });
  $$("#prompt-presets button").forEach((b) => {
    b.onclick = () => {
      state.prompt = PRESETS[b.dataset.preset];
      $("#prompt").value = state.prompt;
      $("#prompt-count").textContent = `${state.prompt.length} 字`;
      saveFree();
    };
  });
  $$("#dur-chips button").forEach((b) => {
    b.onclick = () => { state.duration = Number(b.dataset.dur); syncControls(); saveFree(); };
  });
  $("#steps").addEventListener("change", (e) => { state.steps = Number(e.target.value); saveFree(); });
  $("#seed").addEventListener("change", (e) => { state.seed = Number(e.target.value); saveFree(); });
  $("#btn-dice").onclick = () => { state.seed = Math.floor(Math.random() * 9e15); $("#seed").value = state.seed; saveFree(); };
  $("#turbo").addEventListener("change", (e) => {
    state.turbo = e.target.checked;
    $("#steps").value = state.turbo ? (state.mode === "r2v" ? 4 : 8) : state.steps;
    saveFree();
  });
  $("#ref-size").addEventListener("change", (e) => { state.refSize = e.target.value; });
  const styleSel = $("#style-lora");
  if (styleSel) styleSel.addEventListener("change", (e) => { state.styleLora = e.target.value; saveFree(); });
  $("#btn-generate").onclick = generate;
  $("#btn-pipeline").onclick = () => openPipeline();
  $("#pipe-image-engine").addEventListener("change", () => fillPipeRatios($("#pipe-image-engine").value, null));
  $("#pipe-video-engine").addEventListener("change", () => fillPipeDurations($("#pipe-video-engine").value));
  $("#pipe-cancel").onclick = () => $("#pipe-modal").classList.remove("open");
  $("#pipe-ok").onclick = submitPipeline;
  $("#pipe-modal").addEventListener("click", (e) => { if (e.target.id === "pipe-modal") $("#pipe-modal").classList.remove("open"); });

  $$("#nav [data-view]").forEach((b) => { b.onclick = () => setPage(b.dataset.view); });
  $("#nav-nodes").href = `http://${location.hostname}:8188`;
  $$("#canvas-modes button").forEach((b) => { b.onclick = () => setCanvasMode(b.dataset.cmode); });

  $("#lib-refresh").onclick = renderLibrary;
  const libZip = $("#lib-zip");
  if (libZip) libZip.onclick = () => { window.location.href = "/api/gallery/zip"; };
  $("#jobs-refresh").onclick = renderJobs;
  $$("#lib-filters button").forEach((b) => {
    b.onclick = () => {
      state.libFilter = b.dataset.filter;
      $$("#lib-filters button").forEach((x) => x.classList.toggle("active", x === b));
      renderLibrary();
    };
  });
  let libTimer;
  $("#lib-search").addEventListener("input", () => {
    clearTimeout(libTimer);
    libTimer = setTimeout(renderLibrary, 200);
  });
  $("#player-close").onclick = closePlayer;
  $("#player-modal").addEventListener("click", (e) => { if (e.target.id === "player-modal") closePlayer(); });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closePlayer(); $("#pipe-modal").classList.remove("open"); }
    if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
      if (document.body.dataset.view === "canvas" && document.body.dataset.cmode === "free") {
        e.preventDefault(); generate();
      }
    }
  });
  $("#tl-export").onclick = () => {
    const clips = state.order.map(cardById).filter((c) => c && c.outputs?.length && !isImageFile(c.outputs[0].filename));
    if (!clips.length) return toast("时间线为空");
    const data = clips.map((c, i) => ({
      index: i + 1, mode: c.mode, prompt: c.prompt,
      duration: (c.params.length || 0) / FPS, seed: c.params.seed,
      resolution: `${c.params.width}x${c.params.height}`, file: c.outputs[0].filename,
    }));
    const blob = new Blob([JSON.stringify({ createdAt: new Date().toISOString(), clips: data }, null, 2)], { type: "application/json" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = "h3-storyboard.json";
    a.click();
  };

  /* 漫剧绑定 */
  buildMangaSelects();
  $("#mg-project").onchange = (e) => { flushSave(); selectProject(e.target.value); };
  $("#mg-new").onclick = createProject;
  $("#mg-del").onclick = deleteProject;
  const mgExport = $("#mg-export");
  if (mgExport) mgExport.onclick = () => {
    if (!mg.project) return;
    window.location.href = `/api/projects/${mg.project.id}/export`;
    toast("正在打包项目，稍候自动下载");
  };
  $("#mg-refresh").onclick = () => loadProjects(mg.project?.id);
  $("#mg-gen-setup").onclick = () => startBatch("setup");
  $("#mg-gen-storyboard").onclick = () => startBatch("storyboard");
  $("#mg-gen-videos").onclick = () => startBatch("videos");
  $("#mg-gen-full").onclick = () => startBatch("full");
  $("#mg-title").addEventListener("input", () => { if (mg.project) mg.project.title = $("#mg-title").value; scheduleSave(); });
  $("#mg-style").addEventListener("input", () => { if (mg.project) mg.project.style = $("#mg-style").value; scheduleSave(); });
  ["mg-image-engine", "mg-video-engine", "mg-aspect", "mg-duration", "mg-style-lora"].forEach((id) => {
    $("#" + id).addEventListener("change", scheduleSave);
  });
  $$("#mg-tabs button").forEach((b) => {
    b.onclick = () => { mg.tab = b.dataset.tab; renderManga(); };
  });
  $("#mg-body").addEventListener("input", handleMgInput);
  $("#mg-body").addEventListener("change", handleMgInput);
  $("#mg-body").addEventListener("click", handleMgClick);
}

/* ================= 启动 ================= */
restoreFree();
loadStyles();
buildEngineButtons();
bindControls();
setupCanvas();
setEngine(state.engine, true);
setMode(state.mode);
setPage("canvas");
setCanvasMode(localStorage.getItem("h3-canvas-mode") === "manga" ? "manga" : "free");
syncControls();
renderCards();
renderTimeline();
applyView();
connectWS();
pollHealth();
setInterval(pollHealth, 10000);
setInterval(syncJobs, 5000);
setInterval(() => {
  if (document.body.dataset.view === "jobs") renderJobs();
  if (document.body.dataset.view === "library") renderLibrary();
}, 8000);
loadProjects();
