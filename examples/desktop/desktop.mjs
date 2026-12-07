import {defaultPyodideURL, VFSAdminClient} from "../../pacfs/browser/service.mjs";
import {Peer} from "../../pacfs/browser/rpc.mjs";
import {desktopAuth} from "./auth.mjs";
import {desktopTaskbar} from "./taskbar.mjs";
import {benchmarkVFS} from "./speed-benchmark.mjs";
import {speedDashboard} from "./speed-dashboard.mjs";
import {within} from "./fsmove.mjs";
import {moveDashboard} from "./fsmove-ui.mjs";

const params = new URLSearchParams(location.search);
let wheelURL;

async function resolveWheelURL() {
  const requested = params.get("wheel");
  if (requested) return new URL(requested, location.href).href;
  const manifestURL = new URL("../../dist/desktop/build.json", location.href);
  try {
    const response = await fetch(manifestURL, {cache: "no-cache"});
    if (!response.ok) throw new Error("HTTP " + response.status);
    const build = await response.json();
    if (typeof build.wheel !== "string" || !build.wheel.endsWith(".whl")) {
      throw new Error("Missing wheel path");
    }
    return new URL(build.wheel, manifestURL).href;
  } catch (error) {
    throw new Error("Build desktop assente o non valido. Esegui python -m examples.desktop.prepare.", {cause: error});
  }
}
const pyodideURL = new URL(params.get("pyodide") ?? defaultPyodideURL, location.href).href;
const terminalURL = new URL("../../dist/desktop/pyterm/", location.href);
const auth = desktopAuth({terminalURL, pyodideURL});
const storageKey = "pacfs.desktop.preferences";
const wallpapers = {tramonto: "./wallpapers/tramonto.webp", alba: "./wallpapers/alba.webp"};
const fits = {original: "auto", contain: "contain", cover: "cover", repeat: "auto"};
const palette = [
  ["Notte", "#162133"], ["Inchiostro", "#101827"], ["Grafite", "#272e3a"], ["Ardesia", "#46566a"],
  ["Blu oceano", "#16445a"], ["Verde laguna", "#1c5757"], ["Verde bosco", "#284a3f"], ["Salvia", "#53675e"],
  ["Indaco", "#364671"], ["Viola", "#543f68"], ["Prugna", "#653c57"], ["Rosso mattone", "#724539"],
  ["Sabbia", "#786551"], ["Terra", "#694d42"], ["Nube", "#77808c"], ["Avorio", "#b8ab96"],
];
const types = {
  local: "Memoria del worker", indexeddb: "IndexedDB pubblico", private: "IndexedDB privato",
  directory: "Cartella del PC", google: "Google Drive", microsoft: "OneDrive",
};
const defaultMounts = [
  {type: "local", path: "/work", source: "", readOnly: false},
  {type: "indexeddb", path: "/documenti", source: "desktop-documenti", readOnly: false},
];

function restore() {
  const defaults = {wallpaper: "tramonto", url: "", fit: "cover", color: palette[0][1],
    mounts: defaultMounts, exportRoot: "/", exportReadOnly: false};
  try {
    const saved = JSON.parse(localStorage.getItem(storageKey));
    return saved ? {...defaults, ...saved} : defaults;
  } catch {
    return defaults;
  }
}
const preferences = restore();
function persist() {
  try {
    localStorage.setItem(storageKey, JSON.stringify({
      ...preferences, mounts: preferences.mounts.filter(mount => mount.type !== "directory"),
    }));
  } catch { /* The current desktop remains usable without localStorage. */ }
}

const desktop = document.querySelector("#desktop");
const indicator = document.querySelector("#service-status");
const terminalLauncher = document.querySelector("#open-terminal");
const settingsLauncher = document.querySelector("#open-settings");
const explorerLauncher = document.querySelector("#open-explorer");
const speedLauncher = document.querySelector("#open-speed");
const moveLauncher = document.querySelector("#open-fsmove");
const taskbar = desktopTaskbar();
const terminals = new Map();
let terminalNumber = 0;
let admin, startup, settingsWindow, explorerWindow, speedWindow, speedRun;
let moveWindow, moveClose;
let state = "starting";
let detail = "";
let busy = false;
let stopping = false;
let tabIdPromise;
const directoryHandles = new Map();

function tabId() {
  tabIdPromise ??= (async () => {
    const key = "pacfs.desktop.tab";
    let id = sessionStorage.getItem(key) ?? crypto.randomUUID();
    if (navigator.locks) {
      const claim = candidate => new Promise((resolve, reject) => {
        navigator.locks.request("pacfs-desktop-private:" + candidate, {ifAvailable: true}, lock => {
          resolve(Boolean(lock));
          if (lock) return new Promise(() => {});
        }).catch(reject);
      });
      if (!await claim(id)) {
        id = crypto.randomUUID();
        await claim(id);
      }
    }
    sessionStorage.setItem(key, id);
    return id;
  })();
  return tabIdPromise;
}

function applyWallpaper() {
  const source = preferences.wallpaper === "custom" ? preferences.url : wallpapers[preferences.wallpaper];
  desktop.style.backgroundImage = source ? "url(" + JSON.stringify(new URL(source, location.href).href) + ")" : "none";
  desktop.style.backgroundColor = preferences.color;
  desktop.style.backgroundSize = fits[preferences.fit] ?? "cover";
  desktop.style.backgroundRepeat = preferences.fit === "repeat" ? "repeat" : "no-repeat";
}

function absolute(path) {
  path = path.trim().replace(/\/+$/, "") || (path.trim().startsWith("/") ? "/" : "");
  if (!path.startsWith("/") || path.includes("\\") || path.includes("\0") ||
      path.split("/").slice(1).some(part => part === "." || part === "..") || path.includes("//")) {
    throw new Error("Indica un percorso VFS assoluto, ad esempio /archivio.");
  }
  return path;
}

const backendName = path => "desktop:" + path;
const labels = {starting: "Avvio VFS…", ready: "VFS pronto", stopped: "VFS arrestato", error: "VFS non disponibile"};
const projectionLabels = {emscripten: "SharedArrayBuffer", python: "MessagePort (JSPI)"};

function showState(value, message = "") {
  state = value;
  detail = message;
  indicator.dataset.state = value;
  const summary = message.split("\n", 1)[0];
  indicator.textContent = value === "error" && summary ? labels[value] + " · " + summary : labels[value];
  indicator.title = message;
  const status = settingsWindow?.panel.querySelector("#vfs-status");
  if (status) status.textContent = message ? labels[value] + " · " + message : labels[value];
  renderCommunication();
  updateControls();
}

function renderCommunication() {
  const panel = settingsWindow?.panel;
  if (!panel) return;
  const modes = new Set();
  for (const {session} of terminals.values()) {
    if (session?.projectionMode) modes.add(projectionLabels[session.projectionMode]);
  }
  panel.querySelector("#vfs-channel").textContent = state === "ready" ? "MessagePort" : "—";
  panel.querySelector("#vfs-projection").textContent = state === "ready"
    ? [...modes].join(" · ") || "Nessuna proiezione attiva"
    : "—";
}

function updateControls() {
  moveLauncher.disabled = stopping || Boolean(moveClose);
  const panel = settingsWindow?.panel;
  if (!panel) return;
  panel.querySelector("#vfs-start").disabled = busy || state === "starting" || state === "ready";
  panel.querySelector("#vfs-stop").disabled = busy || state !== "ready";
  for (const button of panel.querySelectorAll("#vfs-mount-form button, #vfs-mounts button")) {
    button.disabled = busy || Boolean(speedRun || moveWindow?.ui.running || moveClose) || state !== "ready";
  }
}

function driveScope({type, readOnly}) {
  if (type === "google") {
    return "https://www.googleapis.com/auth/drive" + (readOnly ? ".readonly" : "");
  }
  return readOnly ? "Files.Read" : "Files.ReadWrite";
}

async function register(client, config) {
  const {path, type, source, readOnly} = config;
  const name = backendName(path);
  if (type === "local") {
    await client.request("register_local", {
      name, directory: "/tmp/pacfs-desktop/" + encodeURIComponent(path), create: true,
    });
  } else if (type === "indexeddb" || type === "private") {
    await client.request("register_indexeddb", {name,
      database: source || path, scope: type === "private" ? "private" : "public",
      ...(type === "private" ? {tab_id: await tabId()} : {})});
  } else if (type === "directory") {
    const handle = directoryHandles.get(path);
    if (!handle) throw new Error("Seleziona di nuovo la cartella del PC.");
    await client.registerDirectory(name, handle);
  } else if (type === "google" || type === "microsoft") {
    await client.registerDrive(name, type, provider => auth.token(provider, driveScope(config)),
      {rootId: source || "root"});
  } else throw new Error("Backend sconosciuto");
  try {
    await client.request("mount", {name, path, read_only: readOnly});
  } catch (error) {
    await client.request("unregister_backend", {name}).catch(() => {});
    throw error;
  }
}

async function startService() {
  if (admin && !admin.closed && state === "ready") return admin;
  if (startup) return startup;
  showState("starting");
  startup = (async () => {
    wheelURL = await resolveWheelURL();
    const client = await VFSAdminClient.start({wheelURL, pyodideURL});
    const failed = [];
    for (const item of preferences.mounts) {
      try { await register(client, item); }
      catch (error) { failed.push(item.path + " (" + error.message + ")"); }
    }
    admin = client;
    showState("ready", failed.join(", "));
    await renderMounts();
    return client;
  })().catch(error => {
    admin?.close();
    admin = null;
    showState("error", error.message);
    throw error;
  }).finally(() => { startup = null; });
  return startup;
}

async function release(session) {
  if (!session) return;
  session.auth?.close();
  const connections = [session.connection, session.directConnection].filter(Boolean);
  for (const {port} of connections) port.close();
  await session.client.request("revoke", {name: session.exportName}).catch(() => {});
  await Promise.all(connections.map(({id}) => session.client.disconnect(id).catch(() => {})));
}

async function stopService() {
  const client = admin;
  if (!client) return;
  stopping = true;
  terminalLauncher.disabled = true;
  explorerLauncher.disabled = true;
  speedLauncher.disabled = true;
  moveLauncher.disabled = true;
  try {
    speedWindow?.ui.stop();
    await speedRun;
    speedWindow?.box.close();
    moveWindow?.box.close();
    await moveClose;
    for (const {box} of terminals.values()) box.close();
    explorerWindow?.box.close();
    await client.stop();
    admin = null;
    showState("stopped");
    await renderMounts();
  } finally {
    stopping = false;
    terminalLauncher.disabled = false;
    explorerLauncher.disabled = false;
    speedLauncher.disabled = false;
    moveLauncher.disabled = false;
  }
}

async function renderMounts() {
  const list = settingsWindow?.panel.querySelector("#vfs-mounts");
  if (!list) return;
  const mounts = admin && state === "ready" ? (await admin.request("status")).mounts : {};
  const rows = preferences.mounts.map(config => {
    const row = document.createElement("li");
    const label = document.createElement("span");
    const remove = document.createElement("button");
    const mounted = Object.hasOwn(mounts, config.path);
    label.textContent = config.path + " · " + types[config.type] +
      (config.readOnly ? " · sola lettura" : "") + (mounted ? "" : " · inattivo");
    remove.textContent = mounted ? "Smonta" : "Rimuovi";
    remove.setAttribute("aria-label", remove.textContent + " " + config.path);
    remove.onclick = () => performVFS(async () => {
      if (mounted) {
        await admin.request("unmount", {path: config.path});
        await admin.request("unregister_backend", {name: backendName(config.path)});
      }
      preferences.mounts = preferences.mounts.filter(item => item.path !== config.path);
      directoryHandles.delete(config.path);
      persist();
      await renderMounts();
    });
    row.append(label, remove);
    return row;
  });
  if (!rows.length) {
    const row = document.createElement("li");
    row.textContent = "Nessun mount configurato.";
    rows.push(row);
  }
  list.replaceChildren(...rows);
  updateControls();
}

function feedback(node, message = "", error = false) {
  node.textContent = message;
  node.dataset.error = String(error);
}

async function performVFS(action, message = settingsWindow?.panel.querySelector("#vfs-feedback")) {
  if (busy) return;
  busy = true;
  updateControls();
  if (message) feedback(message);
  try { await action(); }
  catch (error) {
    if (message) {
      feedback(message, error.message, true);
      message.scrollIntoView({block: "nearest"});
    }
  }
  finally { busy = false; updateControls(); }
}

function windowOptions(title, node, width, height) {
  const top = taskbar.bar.offsetHeight;
  height = Math.min(height, innerHeight - top);
  return {title, mount: node, x: "center", y: top + Math.floor((innerHeight - top - height) / 2),
    width: Math.min(width, innerWidth), height, top, class: ["pacfs-window", "no-full"]};
}

function configureTabs(panel) {
  const tabs = [...panel.querySelectorAll("[role=tab]")];
  const choose = next => {
    for (const tab of tabs) {
      tab.setAttribute("aria-selected", String(tab === next));
      tab.tabIndex = tab === next ? 0 : -1;
      panel.querySelector("#" + tab.getAttribute("aria-controls")).hidden = tab !== next;
    }
  };
  tabs.forEach((tab, index) => {
    tab.onclick = () => choose(tab);
    tab.onkeydown = event => {
      const position = {ArrowLeft: (index + tabs.length - 1) % tabs.length,
        ArrowRight: (index + 1) % tabs.length, Home: 0, End: tabs.length - 1}[event.key];
      if (position === undefined) return;
      event.preventDefault();
      choose(tabs[position]);
      tabs[position].focus();
    };
  });
}

function configureWallpaper(panel) {
  const message = panel.querySelector("#wallpaper-feedback");
  const url = panel.querySelector("#wallpaper-url");
  const fit = panel.querySelector("#wallpaper-fit");
  const options = [...panel.querySelectorAll("[data-wallpaper]")];
  let wallpaperRequest = 0;
  const selectImage = () => options.forEach(button =>
    button.setAttribute("aria-pressed", String(button.dataset.wallpaper === preferences.wallpaper)));
  url.value = preferences.url;
  fit.value = preferences.fit;
  selectImage();
  for (const button of options) {
    button.onclick = () => {
      wallpaperRequest++;
      preferences.wallpaper = button.dataset.wallpaper;
      applyWallpaper();
      selectImage();
      persist();
      feedback(message);
    };
  }
  fit.onchange = () => {
    preferences.fit = fit.value;
    applyWallpaper();
    persist();
  };
  for (const [label, value] of palette) {
    const button = document.createElement("button");
    button.type = "button";
    button.title = label;
    button.setAttribute("aria-label", label);
    button.setAttribute("aria-pressed", String(preferences.color === value));
    button.style.backgroundColor = value;
    button.onclick = () => {
      for (const other of button.parentElement.children) other.setAttribute("aria-pressed", "false");
      button.setAttribute("aria-pressed", "true");
      preferences.color = value;
      applyWallpaper();
      persist();
    };
    panel.querySelector("#palette").append(button);
  }
  panel.querySelector("#wallpaper-url-form").onsubmit = async event => {
    event.preventDefault();
    const submit = event.currentTarget.querySelector("button");
    const request = ++wallpaperRequest;
    submit.disabled = true;
    feedback(message, "Caricamento immagine…");
    try {
      const source = new URL(url.value);
      if (!["http:", "https:"].includes(source.protocol)) throw new Error("Usa un URL HTTP o HTTPS.");
      const image = new Image();
      image.referrerPolicy = "no-referrer";
      image.src = source.href;
      await image.decode();
      if (request !== wallpaperRequest) return;
      preferences.url = source.href;
      preferences.wallpaper = "custom";
      applyWallpaper();
      selectImage();
      persist();
      feedback(message, "Immagine applicata.");
    } catch (error) {
      if (request === wallpaperRequest) feedback(message, "Impossibile caricare l’immagine. " + error.message, true);
    }
    finally { submit.disabled = false; }
  };
}

function configureVFS(panel) {
  const type = panel.querySelector("#vfs-type");
  const path = panel.querySelector("#vfs-path");
  const source = panel.querySelector("#vfs-source");
  const root = panel.querySelector("#export-root");
  const readonly = panel.querySelector("#export-readonly");
  const feedbackNode = panel.querySelector("#vfs-feedback");
  const mountFeedback = panel.querySelector("#vfs-mount-feedback");
  root.value = preferences.exportRoot;
  readonly.checked = preferences.exportReadOnly;
  path.oninvalid = () => feedback(mountFeedback, "Indica un percorso VFS, per esempio " + path.placeholder + ".", true);
  type.onchange = () => {
    const cloud = type.value === "google" || type.value === "microsoft";
    path.placeholder = {google: "/google", microsoft: "/onedrive"}[type.value] ?? "/archivio";
    panel.querySelector("#vfs-source-row").hidden = !cloud && !["indexeddb", "private"].includes(type.value);
    panel.querySelector("#vfs-source-label").textContent = cloud ? "ID cartella (opzionale)" : "Nome database (opzionale)";
    source.value = "";
  };
  panel.querySelector("#vfs-start").onclick = () => performVFS(startService);
  panel.querySelector("#vfs-stop").onclick = () => performVFS(stopService);
  panel.querySelector("#vfs-mount-form").onsubmit = event => {
    event.preventDefault();
    void performVFS(async () => {
      feedback(feedbackNode);
      const config = {type: type.value, path: absolute(path.value), source: source.value.trim(),
        readOnly: panel.querySelector("#vfs-readonly").checked};
      if (preferences.mounts.some(mount => mount.path === config.path)) throw new Error("Percorso già configurato.");
      if (config.type === "directory") {
        if (typeof showDirectoryPicker !== "function") throw new Error("Il browser non supporta la scelta di cartelle.");
        directoryHandles.set(config.path, await showDirectoryPicker({mode: config.readOnly ? "read" : "readwrite"}));
      }
      const cloud = ["google", "microsoft"].includes(config.type);
      if (cloud) {
        const provider = types[config.type];
        feedback(mountFeedback, "Preparazione dell’accesso a " + provider + "…");
        try { await auth.token(config.type, driveScope(config)); }
        catch (error) {
          const reason = error.code === "not_configured"
            ? "Configura " + config.type + ".client_id in examples/desktop/sso.json sul server."
            : error.message;
          throw new Error("Accesso a " + provider + " · " + reason, {cause: error});
        }
        feedback(mountFeedback, "Verifica della cartella su " + provider + "…");
      }
      try {
        await register(admin, config);
        if (cloud) {
          try { await verifyMount(admin, config.path); }
          catch (error) {
            await admin.request("unmount", {path: config.path});
            await admin.request("unregister_backend", {name: backendName(config.path)});
            throw error;
          }
        }
      } catch (error) {
        directoryHandles.delete(config.path);
        throw error;
      }
      preferences.mounts = [...preferences.mounts, config];
      persist();
      path.value = "";
      await renderMounts();
      feedback(mountFeedback, "Mount aggiunto.");
    }, mountFeedback);
  };
  panel.querySelector("#terminal-export-form").onsubmit = event => {
    event.preventDefault();
    try {
      preferences.exportRoot = absolute(root.value);
      preferences.exportReadOnly = readonly.checked;
      persist();
      feedback(feedbackNode, terminals.size || explorerWindow || speedRun || moveWindow ?
        "L’accesso verrà applicato alle prossime connessioni." : "Accesso salvato.");
    } catch (error) { feedback(feedbackNode, error.message, true); }
  };
  showState(state, detail);
  void renderMounts().catch(error => feedback(feedbackNode, error.message, true));
}

async function verifyMount(client, path) {
  const name = "verify:" + crypto.randomUUID();
  await client.request("create_export", {name, root: path, read_only: true});
  let connection;
  try {
    connection = await client.connect(name);
    const peer = new Peer(connection.port);
    try {
      await peer.call("list", {path: "/"});
    } finally { peer.close(); connection.port.close(); }
  } finally {
    await client.request("revoke", {name}).catch(() => {});
    if (connection) await client.disconnect(connection.id).catch(() => {});
  }
}

function settings() {
  if (settingsWindow) {
    if (settingsWindow.box.min) settingsWindow.box.restore();
    settingsWindow.box.focus();
    settingsWindow.panel.querySelector('[aria-selected="true"]').focus();
    return;
  }
  const panel = document.querySelector("#settings-template").content.firstElementChild.cloneNode(true);
  const focus = () => panel.querySelector('[aria-selected="true"]').focus();
  const box = taskbar.open(windowOptions("Impostazioni", panel, 592, 625), {
    focus, onclose() { settingsWindow = null; },
  });
  settingsWindow = {panel, box};
  configureTabs(panel);
  configureWallpaper(panel);
  configureVFS(panel);
  focus();
}

function terminal({catalog, program, title = "Terminale"} = {}) {
  const number = ++terminalNumber;
  const frame = Object.assign(document.createElement("iframe"), {
    title: title + " " + number, className: "terminal-frame",
  });
  const options = windowOptions(title + " " + number, frame, 1000, 660);
  options.y = Math.min(options.y + 24 * (terminals.size % 4), innerHeight - options.height);
  let source;
  const view = {generation: 0, session: null};
  view.box = taskbar.open(options, {
    focus() {
      frame.contentWindow?.focus();
      frame.contentDocument?.querySelector("#cmd")?.focus({preventScroll: true});
    },
    onclose() {
      terminals.delete(source);
      view.generation++;
      void release(view.session);
      view.session = null;
      renderCommunication();
    },
  });
  source = frame.contentWindow;
  terminals.set(source, view);
  const url = new URL("index.html?pacfs=1", terminalURL);
  if (catalog) url.searchParams.set("programs", catalog);
  if (program) url.searchParams.set("program", program);
  frame.src = url.href;
}

function explorer(fileExplorer) {
  if (explorerLauncher.disabled) return;
  if (explorerWindow) {
    if (explorerWindow.box.min) explorerWindow.box.restore();
    explorerWindow.box.focus();
    explorerWindow.ui.focus();
    return;
  }
  const panel = document.querySelector("#explorer-template").content.firstElementChild.cloneNode(true);
  const root = preferences.exportRoot;
  const readOnly = preferences.exportReadOnly;
  const ui = fileExplorer(panel, {readOnly});
  const view = {ui};
  view.box = taskbar.open(windowOptions("Esplora file", panel, 1080, 680), {
    focus: ui.focus,
    onclose() {
      explorerWindow = null;
      ui.close();
      view.peer?.close();
      void release(view.session);
    },
  });
  explorerWindow = view;
  ui.focus();
  void (async () => {
    let session;
    try {
      const client = await startService();
      if (explorerWindow !== view) return;
      const exportName = "explorer:" + crypto.randomUUID();
      session = {client, exportName};
      await client.request("create_export", {name: exportName, root, read_only: readOnly});
      if (explorerWindow !== view) return;
      session.connection = await client.connect(exportName);
      if (explorerWindow !== view) return;
      view.peer = new Peer(session.connection.port);
      view.session = session;
      ui.connect(view.peer);
    } catch (error) {
      if (explorerWindow === view) ui.fail(error);
    } finally {
      if (session && !view.session) await release(session);
    }
  })();
}

async function runSpeed(metrics, signal) {
  if (speedRun) throw new Error("Attendi la pulizia del test precedente.");
  if (busy || speedLauncher.disabled) throw new Error("Attendi la conclusione della configurazione del VFS.");
  if (preferences.exportRoot !== "/" || preferences.exportReadOnly) {
    throw new Error("VFS Speed richiede la radice / in lettura e scrittura in Impostazioni → Servizio VFS → Accesso delle applicazioni.");
  }
  speedRun = (async () => {
    let session, peer;
    try {
      const client = await startService();
      signal.throwIfAborted();
      const exportName = "speed:" + crypto.randomUUID();
      session = {client, exportName};
      await client.request("create_export", {name: exportName, root: "/"});
      signal.throwIfAborted();
      session.connection = await client.connect(exportName);
      peer = new Peer(session.connection.port);
      return await benchmarkVFS(peer, metrics, signal);
    } catch (error) {
      if (error === signal.reason) return "Interrotto durante la preparazione.";
      throw error;
    } finally {
      peer?.close();
      await release(session);
    }
  })();
  updateControls();
  try { return await speedRun; }
  finally {
    speedRun = null;
    updateControls();
  }
}

function speed() {
  if (speedWindow) {
    if (speedWindow.box.min) speedWindow.box.restore();
    speedWindow.box.focus();
    speedWindow.ui.focus();
    return;
  }
  const panel = document.querySelector("#speed-template").content.firstElementChild.cloneNode(true);
  const ui = speedDashboard(panel, runSpeed);
  const box = taskbar.open(windowOptions("VFS Speed", panel, 650, 435), {
    focus: ui.focus,
    onclose() {
      ui.close();
      speedWindow = null;
    },
  });
  speedWindow = {ui, box};
  ui.focus();
}

function mountAt(path) {
  return preferences.mounts.filter(mount => within(path, mount.path))
    .sort((a, b) => b.path.length - a.path.length)[0];
}

function checkMoveMounts(source, destination) {
  const target = mountAt(destination);
  if (!target || target.readOnly) throw new Error("Scegli una destinazione in un mount scrivibile.");
  function locations(path) {
    const root = mountAt(path);
    const entries = preferences.mounts.filter(mount => mount !== root && within(mount.path, path))
      .map(mount => [mount, "/"]);
    if (root) entries.push([root, path.slice(root.path === "/" ? 0 : root.path.length) || "/"]);
    return entries.flatMap(([mount, relative]) => {
      if (["indexeddb", "private"].includes(mount.type)) {
        return [[mount.path, JSON.stringify([mount.type, mount.source || mount.path]), relative]];
      }
      if (["google", "microsoft"].includes(mount.type)) {
        return [[mount.path, JSON.stringify([mount.type, mount.source || "root"]), relative]];
      }
      return [];
    });
  }
  const targets = locations(destination);
  if (locations(source).some(([mount, backend, path]) => targets.some(([otherMount, other, targetPath]) =>
    mount !== otherMount && backend === other && (within(path, targetPath) || within(targetPath, path))))) {
    throw new Error("I due rami puntano alla stessa area di un backend montato più volte.");
  }
}

function openMove() {
  if (moveWindow) {
    if (moveWindow.box.min) moveWindow.box.restore();
    moveWindow.box.focus();
    moveWindow.ui.focus();
    return;
  }
  if (moveClose) return;
  const panel = document.querySelector("#fsmove-template").content.firstElementChild.cloneNode(true);
  const ui = moveDashboard(panel, {
    onActivity: updateControls,
    checkMounts: checkMoveMounts,
    canOverwrite: path => ["local", "indexeddb", "private"].includes(mountAt(path)?.type),
    async connect() {
      if (preferences.exportRoot !== "/" || preferences.exportReadOnly) {
        throw new Error("FSmove richiede la radice / in lettura e scrittura in Impostazioni → Servizio VFS.");
      }
      const client = await startService();
      const exportName = "fsmove:" + crypto.randomUUID();
      const session = {client, exportName};
      try {
        await client.request("create_export", {name: exportName, root: "/"});
        session.connection = await client.connect(exportName);
        const peer = new Peer(session.connection.port);
        return {peer, close() { peer.close(); return release(session); }};
      } catch (error) {
        await release(session);
        throw error;
      }
    },
  });
  const box = taskbar.open(windowOptions("FSmove", panel, 650, 485), {
    focus: ui.focus,
    onclose() {
      moveWindow = null;
      moveClose = ui.close().finally(() => {
        moveClose = null;
        updateControls();
      });
      updateControls();
    },
  });
  moveWindow = {ui, box};
  ui.focus();
}

addEventListener("message", async ({source, origin, data}) => {
  const view = terminals.get(source);
  if (!view || origin !== location.origin || typeof data?.requestId !== "string") return;
  const {type, requestId} = data;
  if (type === "pacfs:terminal-projection" && view.requestId === requestId && view.session &&
      Object.hasOwn(projectionLabels, data.mode)) {
    view.session.projectionMode = data.mode;
    renderCommunication();
    return;
  }
  if (type === "pacfs:terminal-disconnect" && view.requestId === requestId) {
    view.generation++;
    const previous = view.session;
    view.session = null;
    renderCommunication();
    await release(previous);
    return;
  }
  if (type !== "pacfs:terminal-connect") return;
  view.requestId = requestId;
  const generation = ++view.generation;
  const current = () => terminals.get(source) === view && generation === view.generation;
  const previous = view.session;
  view.session = null;
  renderCommunication();
  await release(previous);
  if (!current()) return;
  let session;
  try {
    const client = await startService();
    if (!current()) return;
    const exportName = "terminal:" + crypto.randomUUID();
    session = {client, exportName};
    await client.request("create_export", {name: exportName,
      root: preferences.exportRoot, read_only: preferences.exportReadOnly});
    if (!current()) return;
    const connection = await client.connect(exportName);
    session.connection = connection;
    if (!current()) return;
    const directConnection = await client.connect(exportName);
    session.directConnection = directConnection;
    if (!current()) return;
    const sso = new MessageChannel();
    session.auth = auth.accept(sso.port1);
    source.postMessage({type: "pacfs:terminal-ready", requestId, port: connection.port,
      directPort: directConnection.port, authPort: sso.port2, wheelURL, pyodideURL}, origin,
    [connection.port, directConnection.port, sso.port2]);
    view.session = session;
  } catch (error) {
    if (current()) {
      source.postMessage({type: "pacfs:terminal-ready", requestId, error: error.message}, origin);
    }
  } finally {
    if (view.session !== session) await release(session);
  }
});

applyWallpaper();
if (typeof WinBox !== "function") {
  showState("error", "Esegui python -m examples.desktop.prepare");
  indicator.textContent = "Prepara gli asset del desktop per avviarlo.";
} else {
  taskbar.bindLauncher(terminalLauncher, terminal);
  taskbar.bindLauncher(settingsLauncher, settings);
  taskbar.bindLauncher(explorerLauncher, () => {
    void import("./explorer.mjs").then(({fileExplorer}) => explorer(fileExplorer)).catch(error => {
      alert("Impossibile aprire Esplora file. Verifica gli asset del desktop. " + error.message);
    });
  });
  taskbar.bindLauncher(speedLauncher, speed);
  taskbar.bindLauncher(moveLauncher, openMove);
  void startService().catch(() => {});
}
