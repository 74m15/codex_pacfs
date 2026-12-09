import {childPath, downloadURL} from "./explorer-transfers.mjs";
import {moveDirectory, movePath, within} from "./fsmove.mjs";
import {moveWorker} from "./fsmove-client.mjs";

const number = new Intl.NumberFormat("it-IT", {maximumFractionDigits: 1});
const formatBytes = bytes => number.format(bytes / (bytes >= 1e9 ? 1e9 : 1e6)) +
  (bytes >= 1e9 ? " GB" : " MB");
const operations = {
  source_metadata: "Lettura dei metadati della sorgente",
  destination_metadata: "Controllo della destinazione",
  verify_destination: "Verifica della copia a destinazione",
  prepare_transfer: "Preparazione del trasferimento",
  write: "Scrittura del file",
};

function formatTime(milliseconds) {
  const tenths = Math.floor(milliseconds / 100);
  const hours = Math.floor(tenths / 36_000);
  const minutes = Math.floor(tenths / 600) % 60;
  const seconds = Math.floor(tenths / 10) % 60;
  return [hours, minutes, seconds].map(value => String(value).padStart(2, "0")).join(":") +
    "," + (tenths % 10);
}

function picker(panel, getPeer) {
  const dialog = panel.querySelector(".fsmove-picker");
  const tree = dialog.querySelector(".fsmove-tree");
  const subtitle = dialog.querySelector("h2");
  const selected = dialog.querySelector(".fsmove-selected");
  const status = dialog.querySelector(".fsmove-picker-status");
  const form = dialog.querySelector(".fsmove-new-folder");
  const newFolder = dialog.querySelector('[data-picker="new"]');
  const select = dialog.querySelector('[data-picker="select"]');
  let field, current, generation = 0, creating = false;
  const nodes = new Map();

  function choose(node) {
    nodes.get(current)?.button.setAttribute("aria-pressed", "false");
    current = node.path;
    node.button.setAttribute("aria-pressed", "true");
    selected.textContent = current;
    select.disabled = within(current, moveDirectory);
    newFolder.disabled = creating || within(current, moveDirectory);
  }

  function branch(path, label) {
    const row = document.createElement("li");
    const details = document.createElement("details");
    const title = document.createElement("summary");
    title.textContent = label;
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "Usa " + label;
    button.setAttribute("aria-pressed", "false");
    const children = document.createElement("ul");
    const node = {path, details, button, children, request: null};
    nodes.set(path, node);
    row.append(details);
    details.append(title, button, children);
    button.onclick = () => choose(node);
    details.ontoggle = () => { if (details.open) void expand(node).catch(showError); };
    return row;
  }

  function showError(error) {
    if (!dialog.open) return;
    status.textContent = error.message;
    status.dataset.error = "true";
  }

  function expand(node) {
    if (!node.request) {
      const expected = generation;
      node.request = getPeer().call("list", {path: node.path}).then(entries => {
        if (expected !== generation || !node.details.isConnected) return;
        const folders = entries.filter(entry => entry.kind === "directory")
          .sort((a, b) => a.name.localeCompare(b.name, "it"));
        const added = new Set();
        for (const {name} of folders) {
          const path = childPath(node.path, name);
          if (within(path, moveDirectory) || added.has(path)) continue;
          added.add(path);
          node.children.append(branch(path, name));
        }
      }).catch(error => {
        node.request = null;
        if (expected === generation) throw error;
      });
    }
    node.details.open = true;
    return node.request;
  }

  async function open(input, destination) {
    const expected = ++generation;
    field = input;
    status.textContent = "";
    form.hidden = true;
    newFolder.hidden = !destination;
    subtitle.textContent = destination ? "Scegli la destinazione" : "Scegli la sorgente";
    nodes.clear();
    const root = document.createElement("ul");
    root.append(branch("/", "/"));
    tree.replaceChildren(root);
    choose(nodes.get("/"));
    dialog.showModal();
    try {
      await expand(nodes.get("/"));
      if (!input.value) return;
      let path = "";
      for (const part of movePath(input.value).split("/").filter(Boolean)) {
        path += "/" + part;
        const node = nodes.get(path);
        if (!node || expected !== generation) return;
        choose(node);
        await expand(node);
      }
    } catch (error) {
      if (expected === generation) showError(error);
    }
  }

  newFolder.onclick = () => {
    form.reset();
    form.hidden = false;
    form.elements.folder.focus();
  };
  form.onsubmit = async event => {
    event.preventDefault();
    if (creating) return;
    const expected = generation;
    const parent = nodes.get(current);
    status.textContent = "";
    creating = true;
    newFolder.disabled = true;
    form.querySelector("button").disabled = true;
    try {
      const name = form.elements.folder.value;
      const path = childPath(parent.path, name);
      if (within(path, moveDirectory)) throw new Error("Cartella riservata a FSmove.");
      await getPeer().call("mkdir", {path});
      if (expected !== generation) return;
      await expand(parent);
      if (expected !== generation) return;
      if (!nodes.has(path)) parent.children.append(branch(path, name));
      choose(nodes.get(path));
      form.hidden = true;
    } catch (error) {
      if (expected === generation) showError(error);
    } finally {
      creating = false;
      form.querySelector("button").disabled = false;
      newFolder.disabled = within(current, moveDirectory);
    }
  };
  select.onclick = () => {
    field.value = current;
    field.dispatchEvent(new Event("input", {bubbles: true}));
    dialog.close();
  };
  dialog.querySelector('[data-picker="cancel"]').onclick = () => dialog.close();
  dialog.addEventListener("close", () => { generation++; });
  return {open, close() { if (dialog.open) dialog.close(); }};
}

export function moveDashboard(panel, {connect, onActivity, getMounts}) {
  const select = selector => panel.querySelector(selector);
  const control = key => select("[data-move-" + key + "]");
  const setup = select(".fsmove-paths");
  const prompt = select(".fsmove-resume");
  const dashboard = select(".fsmove-dashboard");
  const times = select(".fsmove-times");
  const conflict = select(".fsmove-conflict");
  const status = select(".fsmove-status");
  const controls = select(".fsmove-controls");
  const source = setup.elements.source;
  const destination = setup.elements.destination;
  const pick = picker(panel, () => peer);
  let worker, peer, job, active, joining, lastCopy;
  let closed = false, clearing = false, startupPrompt = false, pausing = false, failed = false, hasLog = false;
  let leave;
  const lifetime = new Promise(resolve => { leave = resolve; });

  function message(text, error = false, preparing = false) {
    status.dataset.error = String(error);
    control("message").textContent = text;
    control("warning").hidden = !preparing;
  }

  function renderTime({scan, copy, uncertain = 0}) {
    control("scan-time").textContent = formatTime(scan);
    control("copy-time").textContent = formatTime(copy);
    control("total-time").textContent = formatTime(scan + copy);
    control("timing-note").hidden = !uncertain;
    control("timing-note").textContent = uncertain
      ? "Tempo attivo stimato. Intervalli senza conferma del worker esclusi: " + uncertain + "."
      : "";
    times.hidden = false;
  }

  function applySnapshot(reply) {
    job = reply.job;
    hasLog = reply.hasLog;
    if (!closed && reply.timing) renderTime(reply.timing);
    if (reply.error) throw new Error(reply.error);
    return reply.result;
  }

  function update() {
    if (closed) return;
    const ready = Boolean(worker) && !failed;
    setup.hidden = !ready || startupPrompt || Boolean(job) || Boolean(active);
    prompt.hidden = !ready || !startupPrompt;
    controls.hidden = !ready || startupPrompt;
    control("start").textContent = job ? "Riprendi" : "Start";
    control("start").disabled = !ready || clearing || Boolean(active) ||
      (!job && !(source.value.trim() && destination.value.trim()));
    control("pause").disabled = !active || pausing;
    control("stop").disabled = clearing || (!active && !job);
    control("resume").disabled = clearing;
    control("discard").disabled = clearing;
    control("log").hidden = !hasLog;
    control("log").disabled = !ready;
  }

  function report({phase, job, entries, current, counts, uploaded = 0, prepared = 0, waitingCheckpoint = 0,
    fraction = 0, oneDriveRate = 0, fileRate = 0}) {
    if (closed) return;
    if (job && !hasLog) {
      hasLog = true;
      update();
    }
    if (phase) dashboard.hidden = false;
    if (current) {
      control("current").textContent = current;
      control("current").title = current;
    }
    const progress = dashboard.querySelector("progress");
    if (phase === "scan") {
      lastCopy = null;
      progress.removeAttribute("value");
      control("percent").textContent = "";
      const {dirs = 0, files = 0, bytes: knownBytes = 0, unknown = 0} = counts ?? {};
      control("dirs").textContent = dirs + " lette";
      control("files").textContent = files + " letti";
      control("bytes").textContent = formatBytes(knownBytes) + " rilevati" +
        (unknown ? " + " + unknown + " senza dimensione" : "");
      control("skipped").hidden = true;
    } else if (phase === "copy") {
      if (!control("warning").hidden) message("Copia in corso…");
      lastCopy = {phase, entries, oneDriveRate, fileRate};
      const {done, total, skipped} = job;
      const processed = done.dirs + done.files + skipped.dirs + skipped.files;
      const ratio = entries === 0 ? 1 : (processed + fraction) / entries;
      progress.value = ratio;
      control("percent").textContent = number.format(ratio * 100) + "%";
      control("dirs").textContent = done.dirs + " copiate · " + (total.dirs - done.dirs - skipped.dirs) + " da copiare";
      control("files").textContent = done.files + " copiati · " +
        (total.files - done.files - skipped.files) + " da copiare" +
        (fileRate ? " · " + number.format(fileRate) + " file/s medi" : "");
      const remaining = Math.max(0, total.bytes - done.bytes - skipped.bytes - uploaded);
      const unknown = total.unknown - skipped.unknown;
      const details = [];
      if (uploaded) details.push(formatBytes(uploaded) + " confermati nei trasferimenti in corso");
      if (prepared) details.push(formatBytes(prepared) + " preparati per la scrittura");
      if (waitingCheckpoint) details.push("Salvataggio checkpoint per " + waitingCheckpoint + " file");
      if (oneDriveRate) details.push(number.format(oneDriveRate / 1024 ** 2) + " MiB/s medi su OneDrive");
      control("bytes").textContent = formatBytes(done.bytes) + " copiati · " +
        formatBytes(remaining) + " da scrivere" + (unknown > 0 ? " + file di dimensione ignota" : "") +
        (details.length ? " · " + details.join(" · ") : "");
      control("skipped").textContent = "Saltati: " + skipped.dirs + " cartelle, " + skipped.files + " file.";
      control("skipped").hidden = !(skipped.dirs || skipped.files);
    }
  }

  function showConflict(pending) {
    conflict.hidden = !pending;
    conflict.onclick = null;
    if (!pending) return;
    const {id, target, overwrite, problem} = pending;
    conflict.setAttribute("aria-label", problem ? "Errore durante la copia" : "Conflitto a destinazione");
    conflict.querySelector("p").textContent = problem
      ? (operations[problem.operation] ?? "Trasferimento del file") + " · " +
        problem.source + " → " + problem.target + " · " + problem.message
      : "Esiste già " + target + ". Scegli come proseguire." +
        (overwrite ? "" : " Per questo elemento sono disponibili Salta e Rinomina copia.");
    const skip = conflict.querySelector('[value="skip"]');
    skip.textContent = problem ? "Salta file" : "Salta";
    conflict.querySelector('[value="pause"]').hidden = !problem;
    conflict.querySelector('[value="rename"]').hidden = Boolean(problem);
    const replace = conflict.querySelector('[value="overwrite"]');
    replace.hidden = Boolean(problem);
    replace.disabled = !overwrite;
    skip.focus();
    conflict.onclick = ({target: button}) => {
      if (!button.matches("button:not(:disabled):not([hidden])")) return;
      worker.send("choose", {conflict: id, choice: button.value});
      conflict.onclick = null;
    };
  }

  function receive(data) {
    if (closed) return;
    if (data.type === "progress") report(data.progress);
    else if (data.type === "timing") renderTime(data.timing);
    else if (data.type === "conflict") showConflict(data.conflict);
    else if (data.type === "failure") {
      failed = true;
      showConflict(null);
      message(data.error + " Riapri FSmove per riprendere dal checkpoint.", true);
      update();
    }
  }

  async function start() {
    if (closed || clearing || active || !worker || failed) return;
    startupPrompt = false;
    pausing = false;
    if (job?.phase === "copy") {
      message("Copia in corso…");
    } else {
      message("Preparazione della copia…", false, true);
      report({phase: "scan", current: source.value});
    }
    active = (async () => {
      try {
        const result = applySnapshot(await worker.request("run", {
          paths: {source: source.value, destination: destination.value,
            convertGoogleApps: setup.elements.convertGoogleApps.checked,
            batchContents: setup.elements.batchContents.checked}, mounts: getMounts(),
        }));
        if (result.paused) {
          if (lastCopy && job?.phase === "copy") report({...lastCopy, job, current: "In pausa"});
          if (!clearing) message("Copia in pausa. Puoi riprenderla da questa finestra o al prossimo avvio.");
          return;
        }
        const errors = result.exportErrors ? " · Errori di esportazione nel log: " + result.exportErrors : "";
        const skipped = result.copyErrors ? " · File saltati per errore: " + result.copyErrors : "";
        const batched = result.batchedFiles ? " · File scritti in batch: " + result.batchedFiles : "";
        message("Copia completata · " + result.done.files + " file e " + result.done.dirs + " cartelle" +
          errors + skipped + batched + ".");
      } catch (error) {
        if (lastCopy && job?.phase === "copy") report({...lastCopy, job, current: "Copia sospesa"});
        if (!failed) message(error.message, true);
      }
    })();
    onActivity();
    update();
    await active;
    active = null;
    onActivity();
    update();
  }

  function pause() {
    if (active) {
      pausing = true;
      worker.send("pause");
    }
    update();
  }

  async function discard() {
    if (clearing || closed || failed) return;
    clearing = true;
    pause();
    message("Interruzione della copia…");
    joining = (async () => {
      try {
        await active;
        const reply = await worker.request("discard");
        if (reply.error) throw new Error(reply.error);
        job = reply.job;
        hasLog = reply.hasLog;
        startupPrompt = false;
        dashboard.hidden = true;
        message("Copia interrotta. Puoi configurare una nuova copia.");
      } catch (error) { message(error.message, true); }
    })();
    onActivity();
    await joining;
    clearing = false;
    joining = null;
    onActivity();
    update();
  }

  control("start").onclick = control("resume").onclick = () => { void start(); };
  control("pause").onclick = pause;
  control("stop").onclick = control("discard").onclick = () => { void discard(); };
  control("log").onclick = async () => {
    try {
      const {result: log, error} = await worker.request("log");
      if (error) throw new Error(error);
      if (closed) return;
      const file = new Blob([JSON.stringify(log, null, 2)], {type: "application/json"});
      downloadURL(file, "log-fsmove-" + log.id + ".json");
    } catch (error) { if (!closed) message(error.message, true); }
  };
  setup.onsubmit = event => {
    event.preventDefault();
    if (!control("start").disabled) void start();
  };
  setup.oninput = update;
  for (const button of panel.querySelectorAll("[data-pick]")) {
    button.onclick = () => void pick.open(setup.elements[button.dataset.pick], button.dataset.pick === "destination");
  }

  async function register() {
    message("Connessione al VFS…");
    if (!navigator.locks) throw new Error("Il browser non può coordinare FSmove tra più schede.");
    await navigator.locks.request("pacos:fsmove", {ifAvailable: true}, async lock => {
      if (closed) return;
      if (!lock) throw new Error("FSmove è aperto in un’altra scheda. Chiudilo lì e riapri questa finestra.");
      const session = await connect();
      try {
        if (closed) return;
        peer = session.peer;
        worker = moveWorker(session.workerPort, receive);
        const initial = await worker.ready;
        if (closed) return;
        applySnapshot(initial);
        if (job) {
          source.value = job.source;
          destination.value = job.destination;
          setup.elements.convertGoogleApps.checked = job.convertGoogleApps;
          setup.elements.batchContents.checked = job.batchContents;
          startupPrompt = true;
          control("paths").textContent = "Copia salvata da " + job.source + " a " + job.destination + ".";
        } else {
          times.hidden = true;
        }
        message("");
        update();
        if (job) control("resume").focus();
        await lifetime;
        await active;
        await joining;
      } finally {
        worker?.close();
        await session.close();
      }
    });
  }

  const connection = register().catch(error => { if (!closed) message(error.message, true); });
  return {
    focus() { (startupPrompt ? control("resume") : setup.hidden ? panel : source).focus(); },
    get running() { return Boolean(active) || clearing; },
    close() {
      closed = true;
      worker?.send("pause");
      pick.close();
      leave();
      return connection;
    },
  };
}
