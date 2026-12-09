import {Peer} from "../../pacfs/browser/rpc.mjs";
import {FSmove, within} from "./fsmove.mjs";

let copy;
let mounts = [];
let controller;
let conflict;
let nextConflict = 0;
let lastLog;

function mountAt(path) {
  return mounts.filter(mount => within(path, mount.path))
    .sort((a, b) => b.path.length - a.path.length)[0];
}

function checkMounts(source, destination) {
  const target = mountAt(destination);
  if (!target || target.readOnly) throw new Error("Scegli una destinazione in un mount scrivibile.");
  function locations(path) {
    const root = mountAt(path);
    const entries = mounts.filter(mount => mount !== root && within(mount.path, path))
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

function report({job, ...progress}) {
  const counts = job && {total: job.total, done: job.done, skipped: job.skipped, next: job.next};
  self.postMessage({type: "progress", progress: {...progress, job: counts}});
}

function snapshot() {
  const job = copy?.job;
  return {job: job ? {phase: job.phase, source: job.source, destination: job.destination,
    total: job.total, done: job.done, skipped: job.skipped, next: job.next,
    convertGoogleApps: job.convertGoogleApps !== false, batchContents: job.batchContents === true} : null,
    timing: copy?.elapsed(), hasLog: Boolean(job || lastLog)};
}

function resolveConflict(info, signal) {
  return new Promise((resolve, reject) => {
    const id = ++nextConflict;
    function finish() {
      signal.removeEventListener("abort", cancel);
      conflict = null;
      self.postMessage({type: "conflict", conflict: null});
    }
    function cancel() {
      finish();
      reject(signal.reason);
    }
    const choices = info.problem ? ["skip", "pause"] : ["skip", "rename", "overwrite"];
    conflict = {id, choose(choice) {
      if (!choices.includes(choice)) return;
      if (choice === "pause") {
        controller.abort();
        return;
      }
      finish();
      resolve(choice);
    }};
    signal.addEventListener("abort", cancel, {once: true});
    self.postMessage({type: "conflict", conflict: {id, ...info}});
  });
}

async function run(paths, configuredMounts) {
  if (controller) throw new Error("Una copia è già in corso.");
  mounts = configuredMounts;
  controller = new AbortController();
  const {signal} = controller;
  let previous;
  function reportTiming() {
    const timing = copy.elapsed();
    if (previous?.scan === timing.scan && previous.copy === timing.copy &&
        previous.uncertain === timing.uncertain) return;
    previous = timing;
    self.postMessage({type: "timing", timing});
  }
  const interval = setInterval(reportTiming, 500);
  try {
    const task = copy.run(signal, resolveConflict, paths);
    reportTiming();
    const result = await task;
    lastLog = result.log;
    return {done: result.done, exportErrors: lastLog.exportErrors.length, copyErrors: lastLog.copyErrors.length,
      batchedFiles: lastLog.batchedFiles};
  } catch (error) {
    if (error === signal.reason) return {paused: true};
    throw error;
  } finally {
    clearInterval(interval);
    controller = null;
  }
}

self.onmessage = async ({data}) => {
  const {id, method} = data;
  let result;
  try {
    switch (method) {
      case "init":
        copy = new FSmove(new Peer(data.port), {report, checkMounts, direct: true, resolveError: resolveConflict,
          isOneDrive: path => mountAt(path)?.type === "microsoft",
          canOverwrite: path => ["local", "indexeddb", "private"].includes(mountAt(path)?.type)});
        await copy.load();
        break;
      case "run":
        result = await run(data.paths, data.mounts);
        break;
      case "pause":
        controller?.abort();
        return;
      case "choose":
        if (conflict?.id === data.conflict) {
          conflict.choose(data.choice);
        }
        return;
      case "discard":
        if (controller) throw new Error("Attendi la sospensione della copia.");
        await copy.load();
        lastLog = await copy.discard() ?? lastLog;
        break;
      case "log":
        result = copy.copyLog() ?? lastLog;
        if (!result) throw new Error("Nessun log di copia disponibile.");
        break;
      case "boundary":
        copy?.clock.sample(data.wall);
        return;
      default:
        throw new Error("Comando FSmove sconosciuto.");
    }
    self.postMessage({id, result, ...snapshot()});
  } catch (error) {
    self.postMessage({id, error: error.message, ...snapshot()});
  }
};
