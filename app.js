/* Reelwright frontend. Talks to the backend via:
   POST /api/generate, GET /api/jobs/{id}, GET /api/jobs/{id}/result, POST /api/jobs/{id}/audio */
(() => {
  "use strict";

  /* ---------- Configuration ---------- */
  const DEFAULT_BASE = "http://127.0.0.1:8000";
  const POLL_MS = 1500, MAX_POLL_FAILS = 5, MAX_WAIT_MS = 30 * 60 * 1000;

  // What the UI offers. Replaced by the backend's GET /api/capabilities if it exists.
  // Anything not confirmed is shown as unavailable instead of faked.
  const CAPS = {
    resolutions: [480, 720],          // 1080 stays disabled until the backend lists it
    voice: false,                     // true only when the backend implements voice generation
    music: false, sfx: false,
    accents: ["Indian", "American", "British", "Australian"],
    languages: ["English", "Hindi", "Marathi", "Spanish", "French"],
    voices: ["Female", "Male", "Neutral"],
  };

  const STYLES = [
    ["Roblox", "linear-gradient(135deg,#e2231a,#ff9a3c)"],
    ["Anime", "linear-gradient(135deg,#ff5fa2,#7a5cff)"],
    ["Animals", "linear-gradient(135deg,#6bcf63,#2a8f6b)"],
    ["AI Humans", "linear-gradient(135deg,#3de0d0,#3a6cff)"],
    ["Minecraft", "linear-gradient(135deg,#5aa02c,#7a4b1f)"],
    ["3D Cartoon", "linear-gradient(135deg,#ffb23d,#ff5f6d)"],
    ["Photorealistic", "linear-gradient(135deg,#8d99ae,#1d2433)"],
    ["Fantasy", "linear-gradient(135deg,#9b5cff,#2dd4bf)"],
    ["Cyberpunk", "linear-gradient(135deg,#ff2bd6,#16e0ff)"],
    ["Clay Animation", "linear-gradient(135deg,#d98c5f,#a85a3a)"],
    ["Comic Book", "linear-gradient(135deg,#ffd23f,#ee4266)"],
    ["Watercolor", "linear-gradient(135deg,#8fd3f4,#f6a6c1)"],
  ];
  const RATIOS = [["16:9", "16:9 Landscape"], ["9:16", "9:16 Portrait"], ["1:1", "1:1 Square"], ["custom", "Custom"]];
  const ALL_RES = [480, 720, 1080];
  const STYLE_HINTS = {
    "Roblox": "blocky Roblox-style characters, bright plastic materials",
    "Anime": "hand-drawn anime look, expressive eyes, dynamic framing",
    "Animals": "lifelike animal characters, natural habitat",
    "AI Humans": "realistic digital human characters",
    "Minecraft": "voxel world, cubic blocks, pixel textures",
    "3D Cartoon": "polished 3D cartoon, soft rounded shapes, vivid colour",
    "Photorealistic": "photorealistic, natural lighting, shallow depth of field",
    "Fantasy": "epic fantasy world, magical atmosphere, painterly light",
    "Cyberpunk": "neon-lit rain-soaked city, holographic signs, high contrast",
    "Clay Animation": "stop-motion clay figures, visible fingerprints, handmade sets",
    "Comic Book": "inked comic panels, halftone shading, bold outlines",
    "Watercolor": "flowing watercolor washes, soft bleeding edges, paper texture",
  };

  /* ---------- Helpers ---------- */
  const $ = (id) => document.getElementById(id);
  const show = (el, on = true) => el.classList.toggle("hidden", !on);
  const store = {
    get: (k) => { try { return localStorage.getItem(k); } catch { return null; } },
    set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* storage unavailable */ } },
  };
  let base = (store.get("rw_base") || DEFAULT_BASE).replace(/\/+$/, "");
  const api = (p) => base + p;

  const state = { jobId: null, polling: false, cancelled: false, videoUrl: null, busy: false };

  function opt(sel, items, selected) {
    sel.innerHTML = "";
    items.forEach(([v, t]) => {
      const o = document.createElement("option");
      o.value = v; o.textContent = t; sel.appendChild(o);
    });
    if (selected) sel.value = selected;
  }
  const pair = (a) => a.map((x) => [x.toLowerCase(), x]);

  /* ---------- Build static UI ---------- */
  function buildStyles() {
    const box = $("styles");
    STYLES.forEach(([name, g], i) => {
      const l = document.createElement("label");
      l.className = "style";
      l.innerHTML = '<input type="radio" name="style"><div class="card"><span></span></div>';
      const inp = l.querySelector("input");
      inp.value = name; inp.checked = i === 0; inp.setAttribute("aria-label", name);
      l.querySelector(".card").style.setProperty("--g", g);
      l.querySelector("span").textContent = name;
      box.appendChild(l);
    });
  }

  function buildSegs() {
    RATIOS.forEach(([v, t], i) => {
      const l = document.createElement("label");
      l.innerHTML = '<input type="radio" name="ratio"><span></span>';
      l.querySelector("input").value = v; l.querySelector("input").checked = i === 0;
      l.querySelector("span").textContent = t;
      $("ratios").appendChild(l);
    });
    renderResolutions();
  }

  function renderResolutions() {
    const box = $("resolutions");
    const prev = (box.querySelector("input:checked") || {}).value;
    box.innerHTML = "";
    ALL_RES.forEach((r) => {
      const ok = CAPS.resolutions.includes(r);
      const l = document.createElement("label");
      l.innerHTML = '<input type="radio" name="res"><span></span>';
      const i = l.querySelector("input");
      i.value = r; i.disabled = !ok;
      l.querySelector("span").textContent = r + "p";
      if (!ok) l.title = "Not supported by the configured generation model";
      box.appendChild(l);
    });
    const want = CAPS.resolutions.includes(+prev) ? +prev : Math.min(...CAPS.resolutions);
    const pick = box.querySelector(`input[value="${want}"]`);
    if (pick) pick.checked = true;
    const missing = ALL_RES.filter((r) => !CAPS.resolutions.includes(r));
    $("resHint").textContent = missing.length ? "(" + missing.map((r) => r + "p").join(", ") + " not supported by this model)" : "";
    updateFrame();
  }

  function renderVoice() {
    const v = CAPS.voice;
    opt($("vGender"), pair(CAPS.voices));
    opt($("vAge"), [["young", "Young"], ["mature", "Mature"], ["elderly", "Elderly"]], "mature");
    opt($("vTone"), [["calm", "Calm"], ["energetic", "Energetic"], ["emotional", "Emotional"], ["scary", "Scary"], ["documentary", "Documentary"]]);
    opt($("vAccent"), pair(CAPS.accents));
    opt($("vLang"), pair(CAPS.languages));
    opt($("vKind"), [["narration", "Narration"], ["dialogue", "Character dialogue"]]);
    $("modeVoice").disabled = !v;
    show($("voiceBadge"), !v);
    $("voiceBadge").textContent = "Not available on this backend";
    $("voiceFields").disabled = !v;
    const note = $("voiceNote");
    show(note, !v);
    note.textContent = "Voice generation is not implemented by the connected backend, so these controls are turned off. Choose No voice and upload your own audio after generation.";
    if (!v && $("modeVoice").checked) $("modeNone").checked = true;
    // Music / effects only where supported
    const ex = $("extras");
    ex.innerHTML = "";
    [["music", "Background music"], ["sfx", "Sound effects"]].forEach(([k, t]) => {
      const l = document.createElement("label");
      l.className = "btn-sm";
      l.style.opacity = CAPS[k] ? 1 : .5;
      l.innerHTML = '<input type="checkbox"> <span></span>';
      l.querySelector("span").textContent = t + (CAPS[k] ? "" : " (unavailable)");
      const c = l.querySelector("input"); c.id = "x_" + k; c.disabled = !CAPS[k];
      ex.appendChild(l);
    });
    syncMode();
  }

  function syncMode() {
    const voice = $("modeVoice").checked;
    show($("voiceFields"), voice || !CAPS.voice);
    if (!CAPS.voice) show($("voiceFields"), true);
    show($("noneInfo"), !voice);
  }

  /* ---------- Dimensions & frame ---------- */
  function ratioPair() {
    const v = document.querySelector('input[name="ratio"]:checked').value;
    if (v === "custom") {
      const w = Math.max(1, Math.min(32, +$("cw").value || 1));
      const h = Math.max(1, Math.min(32, +$("ch").value || 1));
      return [w, h];
    }
    return v.split(":").map(Number);
  }
  function dims() {
    const [w, h] = ratioPair();
    const res = +document.querySelector('input[name="res"]:checked').value;
    const even = (n) => Math.max(2, Math.round(n / 2) * 2);
    return w >= h ? { width: even(res * w / h), height: res } : { width: res, height: even(res * h / w) };
  }
  function updateFrame() {
    const [w, h] = ratioPair();
    const d = dims();
    document.documentElement.style.setProperty("--ar", (w / h).toFixed(4));
    if (!state.busy && !state.videoUrl) $("ovSmall").textContent = `${w}:${h}, ${d.width} × ${d.height}`;
    show($("customRow"), document.querySelector('input[name="ratio"]:checked').value === "custom");
  }

  /* ---------- Prompt tools ---------- */
  function enhance() {
    const p = $("prompt").value.trim();
    if (!p) return flash("Write a short idea first, then enhance it.");
    const style = document.querySelector('input[name="style"]:checked').value;
    const add = `${STYLE_HINTS[style]}; cinematic camera movement, dramatic lighting, rich detail, smooth motion`;
    if (!p.includes(add)) $("prompt").value = `${p.replace(/[.\s]+$/, "")}. Style: ${add}.`;
    $("prompt").dispatchEvent(new Event("input"));
  }
  function flash(msg) { showError(msg, "Heads up"); }

  /* ---------- Errors / status UI ---------- */
  function showError(msg, title = "Something went wrong") {
    const e = $("err");
    e.innerHTML = "";
    const b = document.createElement("b"); b.textContent = title + ". ";
    e.append(b, document.createTextNode(msg));
    show(e, true);
  }
  const clearError = () => show($("err"), false);

  function setBusy(on) {
    state.busy = on;
    $("go").disabled = on;
    $("go").innerHTML = on ? '<span class="spin"></span><span>Generating…</span>' : "<span>Generate video</span>";
    $("frame").classList.toggle("busy", on);
    show($("cancelBtn") || document.createElement("i"), on);
  }

  function setProgress(pct, stageText, scene, scenesArr) {
    pct = Math.max(0, Math.min(100, Math.round(pct)));
    $("bar").style.width = pct + "%";
    $("meter").setAttribute("aria-valuenow", pct);
    $("pct").textContent = pct + "%";
    $("stage").textContent = stageText;
    $("curScene").textContent = scene || "";
    $("ovBig").textContent = pct + "%";
    $("ovSmall").textContent = stageText;
    const box = $("scenes");
    box.innerHTML = "";
    (scenesArr || []).forEach((s, i) => {
      const st = normStatus(s.status);
      const d = document.createElement("div");
      d.className = "scene " + (st === "done" ? "done" : st === "running" ? "run" : st === "failed" ? "fail" : "");
      d.innerHTML = '<span class="ic"></span><span class="t"></span><em></em>';
      d.querySelector(".t").textContent = s.title || s.description || s.prompt || `Scene ${s.index ?? i + 1}`;
      d.querySelector("em").textContent = st === "done" ? "Done" : st === "running" ? "Rendering" : st === "failed" ? "Failed" : "Queued";
      box.appendChild(d);
    });
  }

  function normStatus(s) {
    s = String(s || "").toLowerCase();
    if (["completed", "complete", "succeeded", "success", "done", "finished", "ready"].includes(s)) return "done";
    if (["failed", "error", "cancelled", "canceled"].includes(s)) return "failed";
    if (["running", "processing", "in_progress", "generating", "rendering", "started"].includes(s)) return "running";
    return "queued";
  }

  /* ---------- Networking ---------- */
  async function req(path, opts) {
    let r;
    try { r = await fetch(api(path), opts); }
    catch { throw new Error(`Cannot reach the backend at ${base}. Check that it is running and that the URL in Backend settings is correct (CORS must allow this page).`); }
    if (!r.ok) {
      let detail = "";
      try { const j = await r.clone().json(); detail = j.detail ? (typeof j.detail === "string" ? j.detail : JSON.stringify(j.detail)) : (j.error || j.message || ""); }
      catch { try { detail = (await r.text()).slice(0, 200); } catch { /* ignore */ } }
      const e = new Error(`Backend returned ${r.status}${detail ? ": " + detail : "."}`);
      e.status = r.status; throw e;
    }
    return r;
  }


  async function testBackend() {
    const dot = $("dot");
    const t = $("connText");

    dot.className = "dot";
    t.textContent = "Checking backend…";

    try {
      const r = await fetch(api("/api/options"), {
        cache: "no-store"
      });

      if (!r.ok) {
        throw new Error(`Backend returned ${r.status}`);
      }

      const c = await r.json();

      if (Array.isArray(c.resolutions)) {
        CAPS.resolutions = c.resolutions
          .map(Number)
          .filter(n => ALL_RES.includes(n));
      }

      if (!CAPS.resolutions.length) {
        CAPS.resolutions = [480];
      }

      if (Array.isArray(c.voice_modes)) {
        CAPS.voice = c.voice_modes.includes("ai");
      }

      renderResolutions();
      renderVoice();

      dot.className = "dot on";
      t.textContent = "Backend connected";
    } catch (error) {
      dot.className = "dot off";
      t.textContent = "Backend offline";
      console.error("Backend connection failed:", error);
    }
  }

  /* ---------- Generation ---------- */
  function buildPayload() {
    const prompt = $("prompt").value.trim();
    const [rw, rh] = ratioPair();
    const d = dims();
    const voice = $("modeVoice").checked && CAPS.voice;
    const payload = {
      prompt,
      style: document.querySelector('input[name="style"]:checked').value,
      duration: +$("dur").value,
      aspect_ratio: `${rw}:${rh}`,
      width: d.width, height: d.height,
      resolution: `${document.querySelector('input[name="res"]:checked').value}p`,
      voice: voice ? {
        enabled: true,
        gender: $("vGender").value, age: $("vAge").value, tone: $("vTone").value,
        accent: $("vAccent").value, language: $("vLang").value,
        speed: +$("vSpeed").value, mode: $("vKind").value,
      } : { enabled: false },
    };
    if (CAPS.music) payload.background_music = $("x_music").checked;
    if (CAPS.sfx) payload.sound_effects = $("x_sfx").checked;
    return payload;
  }

  async function generate() {
    clearError();
    if ($("prompt").value.trim().length < 5) return showError("Describe your video in at least a few words.", "Prompt needed");
    resetResult();
    state.cancelled = false;
    setBusy(true);
    show($("progress"), true);
    setProgress(0, "Sending request");
    try {
      const r = await req("/api/generate", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(buildPayload()),
      });
      const j = await r.json();
      const id = j.job_id || j.id;
      if (!id) throw new Error("The backend accepted the request but returned no job_id.");
      state.jobId = id;
      $("jobId").textContent = "Job " + String(id).slice(0, 8);
      await poll(id);
    } catch (e) {
      fail(e.message);
    }
  }

  async function poll(id) {
    const start = Date.now();
    let fails = 0;
    state.polling = true;
    while (state.polling) {
      if (Date.now() - start > MAX_WAIT_MS) throw new Error("Generation took longer than 30 minutes, so the page stopped waiting. The job may still be running on the backend.");
      let job;
      try {
        job = await (await req(`/api/jobs/${encodeURIComponent(id)}`)).json();
        fails = 0;
      } catch (e) {
        if (e.status === 404) throw new Error("The backend does not know this job (it may have restarted). Start a new generation.");
        if (++fails >= MAX_POLL_FAILS) throw new Error("Lost contact with the backend while waiting. " + e.message);
        await sleep(POLL_MS * fails); continue;
      }
      if (state.cancelled) return;
      const st = normStatus(job.status);
      let p = Number(job.progress ?? job.percent ?? 0);
      if (!(p > 1)) p *= 100;
      const scenes = job.scenes || [];
      const total = job.total_scenes || scenes.length;
      const cur = job.current_scene ?? (scenes.findIndex((s) => normStatus(s.status) === "running") + 1 || null);
      const label = cur ? (total ? `Scene ${cur} of ${total}` : `Scene ${cur}`) : "";
      const text = job.stage || job.message || (st === "queued" ? "Queued" : "Generating scenes");
      if (st === "failed") {
        const err = job.error;
        const message = typeof err === "string"
          ? err
          : err?.message || job.message || "The backend reported that generation failed.";
        const action = typeof err === "object" && err?.action ? `\n\nWhat to do: ${err.action}` : "";
        throw new Error(message + action);
      }
      setProgress(st === "done" ? 100 : p, text, label, scenes);
      if (st === "done") { await loadResult(id); return; }
      await sleep(POLL_MS);
    }
  }
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function loadResult(id) {
    setProgress(100, "Fetching video");
    const r = await req(`/api/jobs/${encodeURIComponent(id)}/result`);
    const type = r.headers.get("content-type") || "";
    let url;
    if (type.includes("application/json")) {
      const j = await r.json();
      const link = j.video_url || j.url || j.result_url || j.path;
      if (!link) throw new Error("The job finished, but the backend returned no video file. No video was created.");
      url = /^https?:/i.test(link) ? link : base + (link.startsWith("/") ? "" : "/") + link;
      // Verify the file really exists before presenting it.
      const head = await fetch(url);
      if (!head.ok) throw new Error(`The video file could not be downloaded (status ${head.status}).`);
      const blob = await head.blob();
      if (!blob.size) throw new Error("The backend returned an empty video file.");
      url = URL.createObjectURL(blob);
    } else {
      const blob = await r.blob();
      if (!blob.size) throw new Error("The backend returned an empty video file.");
      url = URL.createObjectURL(blob);
    }
    showVideo(url);
  }

  function showVideo(url) {
    if (state.videoUrl) URL.revokeObjectURL(state.videoUrl);
    state.videoUrl = url;
    const v = $("video");
    v.src = url; show(v, true); show($("overlay"), false);
    v.onerror = () => { fail("The video was received but your browser could not play it."); };
    $("dl").href = url;
    $("dl").download = `reelwright-${String(state.jobId || "video").slice(0, 8)}.mp4`;
    show($("doneBar"), true); show($("upBox"), true);
    state.polling = false; setBusy(false);
    $("frame").classList.remove("busy");
  }

  function fail(msg) {
    state.polling = false;
    setBusy(false);
    show($("progress"), true);

    $("stage").textContent = "Generation failed";
    $("ovBig").textContent = "No video";
    $("ovSmall").textContent = "Check the error below";

    showError(String(msg || "Unknown generation error"), "Video generation failed");
  }

  function resetResult() {
    state.polling = false;
    if (state.videoUrl) { URL.revokeObjectURL(state.videoUrl); state.videoUrl = null; }
    const v = $("video"); v.pause(); v.removeAttribute("src"); v.load(); show(v, false);
    show($("overlay"), true); show($("doneBar"), false); show($("upBox"), false);
    $("upMsg").textContent = "";
  }

  function cancel() {
    state.cancelled = true; state.polling = false;
    setBusy(false);
    $("ovBig").textContent = "Stopped"; $("ovSmall").textContent = "You stopped waiting";
    showError("You stopped watching this job. The backend has no cancel endpoint, so it may keep running.", "Stopped");
  }

  /* ---------- Audio upload ---------- */
  async function uploadAudio() {
    const f = $("audioFile").files[0], msg = $("upMsg");
    if (!state.jobId) return;
    if (!f) { msg.textContent = "Choose an audio file first."; return; }
    if (f.size > 50 * 1024 * 1024) { msg.textContent = "That file is over 50 MB. Choose a smaller one."; return; }
    const btn = $("upBtn"); btn.disabled = true; msg.textContent = "Uploading…";
    try {
      const fd = new FormData(); fd.append("audio", f);
      const r = await req(`/api/jobs/${encodeURIComponent(state.jobId)}/audio`, { method: "POST", body: fd });
      let j = {}; try { j = await r.json(); } catch { /* no body */ }
      msg.textContent = "Audio uploaded. Reloading your video…";
      if (j.status && normStatus(j.status) === "running") { state.polling = true; setBusy(true); await poll(state.jobId); }
      else await loadResult(state.jobId);
      msg.textContent = "Done. The preview now uses your audio.";
    } catch (e) { msg.textContent = ""; showError(e.message, "Audio upload failed"); }
    finally { btn.disabled = false; }
  }

  /* ---------- Wire up ---------- */
  function init() {
    buildStyles(); buildSegs(); renderVoice();

    // Cancel button lives beside the generate button
    const c = document.createElement("button");
    c.id = "cancelBtn"; c.type = "button"; c.className = "ghost hidden"; c.textContent = "Stop";
    c.addEventListener("click", cancel);
    document.querySelector(".dock").appendChild(c);

    $("baseUrl").value = base;
    $("cfgBtn").addEventListener("click", () => {
      const o = $("cfg").classList.toggle("open"); $("cfgBtn").setAttribute("aria-expanded", o);
    });
    $("saveCfg").addEventListener("click", () => {
      const v = $("baseUrl").value.trim().replace(/\/+$/, "");
      if (!/^https?:\/\//i.test(v)) return showError("Enter a full URL such as http://127.0.0.1:8000.", "Invalid backend URL");
      base = v; store.set("rw_base", v); clearError(); testBackend();
    });

    $("prompt").addEventListener("input", () => { $("cnt").textContent = $("prompt").value.length; });
    $("clear").addEventListener("click", () => { $("prompt").value = ""; $("cnt").textContent = 0; $("prompt").focus(); });
    $("enhance").addEventListener("click", enhance);
    $("dur").addEventListener("input", () => { $("durOut").textContent = $("dur").value + " seconds"; });
    $("vSpeed").addEventListener("input", () => { $("vSpeedOut").textContent = (+$("vSpeed").value).toFixed(1) + "×"; });
    ["ratios", "resolutions"].forEach((id) => $(id).addEventListener("change", updateFrame));
    ["cw", "ch"].forEach((id) => $(id).addEventListener("input", updateFrame));
    document.querySelectorAll('input[name="amode"]').forEach((r) => r.addEventListener("change", syncMode));
    $("go").addEventListener("click", generate);
    $("upBtn").addEventListener("click", uploadAudio);

    updateFrame();
    testBackend();
  }
  init();
})();
