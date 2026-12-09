import {encodeBytes, FsError} from "../../pacfs/browser/rpc.mjs";
import {childPath} from "./explorer-transfers.mjs";
import {MoveClock} from "./fsmove-clock.mjs";

export const moveDirectory = "/documenti/FSmove";
const checkpoint = childPath(moveDirectory, ".pacfs-copy.json");
const inventoryPath = id => childPath(moveDirectory, ".pacfs-inventory-" + id + ".json");
const scanPath = (id, index) => childPath(moveDirectory, ".pacfs-scan-" + id + "-" + index + ".json");
const logPath = id => childPath(moveDirectory, "log-fsmove-" + id + ".json");
const encoder = new TextEncoder();
const decoder = new TextDecoder();
const blockSize = 1024 * 1024;
const inventoryBatchSize = 15;
const under = (root, relative) => (root === "/" ? "" : root) + relative;
const googleOfficeFormats = new Map([
  ["application/vnd.google-apps.document", {extension: ".docx", mime: "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}],
  ["application/vnd.google-apps.spreadsheet", {extension: ".xlsx", mime: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}],
  ["application/vnd.google-apps.presentation", {extension: ".pptx", mime: "application/vnd.openxmlformats-officedocument.presentationml.presentation"}],
]);
const isGoogleApp = mime => typeof mime === "string" && mime.startsWith("application/vnd.google-apps.");
const officeName = (name, format) => !format || name.toLowerCase().endsWith(format.extension)
  ? name : name + format.extension;

class ExportReadError extends Error {}
class CopyCheckpointError extends Error {}

class CopyFileError extends Error {
  constructor(error, {source, target}, operation) {
    super(source + " → " + target + " · " + error.message, {cause: error});
    this.problem = {source, target, operation: error.copyOperation ?? operation,
      error: error.name, message: error.message};
  }
}

async function fileOperation(location, operation, run) {
  try { return await run(); }
  catch (error) {
    if (error instanceof CopyCheckpointError || error instanceof CopyFileError) throw error;
    throw new CopyFileError(error, location, operation);
  }
}

export function within(path, root) {
  return path === root || path.startsWith(root === "/" ? "/" : root + "/");
}

export function movePath(path) {
  if (typeof path !== "string") throw new Error("Indica un percorso VFS assoluto.");
  path = path.replace(/\/+$/, "") || (path.startsWith("/") ? "/" : "");
  if (!path.startsWith("/") || (path !== "/" && path.slice(1).split("/").some(part =>
    !part || part === "." || part === ".." || /[\\\0]/.test(part)))) {
    throw new Error("Indica un percorso VFS assoluto.");
  }
  return path;
}

function checkRoots(source, destination) {
  if (within(source, moveDirectory) || within(destination, moveDirectory)) {
    throw new Error("La cartella di lavoro di FSmove è riservata.");
  }
  if (within(destination, source)) {
    throw new Error("La destinazione deve trovarsi fuori dalla sorgente.");
  }
}

function checkTarget(path, job) {
  if (path === job.destination || !within(path, job.destination) || within(path, job.source) ||
      within(path, moveDirectory) || movePath(path) !== path) {
    throw new Error("Percorso di destinazione non valido per questa copia.");
  }
  return path;
}

function oneDriveName(name, directory) {
  // DriveBackend decodes one layer of escaped path components before calling Graph.
  const raw = name.replace(/(?:%[\da-f]{2})+/gi, escapes => decoder.decode(
    Uint8Array.from(escapes.match(/%[\da-f]{2}/gi), part => parseInt(part.slice(1), 16))));
  let safe = raw.replace(/[<>:"/\\|?*\x00-\x1f]/g, "_").replace(/^ +| +$/g, "");
  if (directory) safe = safe.replace(/[. ]+$/, "");
  safe = safe.replace(/^~/, "_");
  if (!safe || safe === "." || safe === "..") safe = "_";
  return safe === raw ? name : safe.replaceAll("%", "%25");
}

function destinationName(parent, name, directory, isOneDrive) {
  return isOneDrive(childPath(parent, name)) ? oneDriveName(name, directory) : name;
}

async function statIfPresent(peer, path) {
  try { return await peer.call("stat", {path}); }
  catch (error) {
    if (error.name !== "FileNotFoundError") throw error;
    return null;
  }
}

async function removeIfPresent(peer, path) {
  try { await peer.call("remove", {path}); }
  catch (error) { if (error.name !== "FileNotFoundError") throw error; }
}

const emptyCounts = () => ({dirs: 0, files: 0, bytes: 0, unknown: 0});

function countItem(counts, item) {
  if (item.kind === "directory") counts.dirs++;
  else {
    counts.files++;
    counts.bytes += item.size ?? 0;
    counts.unknown += Number(item.size == null);
  }
}

function count(items, start = 0, end = items.length) {
  const result = emptyCounts();
  for (let index = start; index < end; index++) countItem(result, items[index]);
  return result;
}
const addCounts = (a, b) => ({
  dirs: a.dirs + b.dirs, files: a.files + b.files, bytes: a.bytes + b.bytes, unknown: a.unknown + b.unknown,
});

function targetNames(entries, parent, convertGoogleApps, isOneDrive) {
  const key = name => isOneDrive(childPath(parent, name)) ? name.toLowerCase() : name;
  const planned = entries.map(entry => {
    const name = officeName(entry.name, convertGoogleApps ? googleOfficeFormats.get(entry.mime_type) : null);
    return {...entry, targetName: destinationName(parent, name, entry.kind === "directory", isOneDrive)};
  });
  // Reserve the names of all entries, including the final names of exports.
  const reserved = new Set(planned.map(entry => key(entry.targetName)));
  const counters = new Map();
  return planned.map(entry => {
    const plannedKey = key(entry.targetName);
    let number = counters.get(plannedKey);
    let {targetName} = entry;
    if (number) {
      do {
        targetName = suggestedName(entry.targetName, number++, entry.kind === "directory");
      } while (reserved.has(key(targetName)));
      reserved.add(key(targetName));
    }
    counters.set(plannedKey, number ?? 1);
    return {...entry, targetName};
  });
}

async function listTree(peer, job, signal, report, checkpointBatch, isOneDrive, direct) {
  const {source, id, scanParts = 0} = job;
  const root = {path: source, children: []};
  const directories = [root];
  const counts = emptyCounts();
  report({current: source, counts: job.total});

  let part = 0;
  for (let offset = 0; offset < directories.length; part++) {
    signal.throwIfAborted();
    const saved = part < scanParts;
    let listings;
    let batch;
    if (saved) {
      listings = JSON.parse(decoder.decode(await peer.readFile(scanPath(id, part))));
      if (!Array.isArray(listings) || !listings.length || listings.length > directories.length - offset ||
          listings.some(entries => !Array.isArray(entries))) throw new Error("Inventario parziale FSmove non valido.");
      batch = directories.slice(offset, offset + listings.length);
    } else {
      batch = directories.slice(offset, offset + inventoryBatchSize);
      const folders = batch.map(({path, item}) => ({path, entry_ids: item?.driveIds ?? item?.entryIds}));
      if (direct) listings = await peer.call("copy_list", {folders});
      else listings = folders.length === 1 ? [await peer.call("list", folders[0])]
        : await peer.call("list_many", {folders});
    }
    signal.throwIfAborted();

    for (const [index, frame] of batch.entries()) {
      const parent = frame.item ? under(job.destination, frame.item.relative) : job.destination;
      for (const {name, targetName, kind, size, version, revision, entry_id, drive_id, mime_type, created_at} of
        targetNames(listings[index], parent, job.convertGoogleApps !== false, isOneDrive)) {
        const path = childPath(frame.path, name);
        if (within(path, moveDirectory)) continue;
        if (kind !== "directory" && kind !== "file") throw new Error("Tipo non supportato: " + path);
        if (kind === "file" && size != null && (!Number.isSafeInteger(size) || size < 0)) {
          throw new Error("Dimensione non valida: " + path);
        }
        const relative = childPath(frame.item?.relative ?? "/", targetName);
        const item = {relative, kind, size: isGoogleApp(mime_type) ? null : size ?? null, version: version ?? null};
        if (mime_type != null) item.mimeType = mime_type;
        if (isGoogleApp(mime_type) && size != null) item.sourceSize = size;
        if (revision != null) item.revision = revision;
        if (typeof created_at === "string" && Number.isFinite(Date.parse(created_at))) item.createdAt = created_at;
        const sourceRelative = path.slice(source === "/" ? 0 : source.length);
        if (sourceRelative !== relative) item.sourceRelative = sourceRelative;
        if (entry_id != null) item.entryIds = [...(frame.item?.entryIds ?? []), entry_id];
        if (drive_id != null) item.driveIds = [...(frame.item?.driveIds ?? frame.item?.entryIds ?? []), drive_id];
        const node = {item};
        frame.children.push(node);
        countItem(counts, item);
        if (kind === "directory") {
          node.path = path;
          node.children = [];
          directories.push(node);
        }
      }
    }
    if (!saved) {
      // The cursor is advanced only after the immutable batch has been saved.
      await peer.writeFile(scanPath(id, part), encoder.encode(JSON.stringify(listings)));
      await checkpointBatch(part + 1, {...counts});
      report({current: batch.at(-1).path, counts: {...counts}});
    }
    offset += batch.length;
  }
  if (part < scanParts) throw new Error("Inventario parziale FSmove incompleto.");

  // The checkpoint uses depth-first order with contiguous subtrees for skips and renames.
  const items = [];
  const stack = [{node: root, next: 0}];
  while (stack.length) {
    signal.throwIfAborted();
    const cursor = stack.at(-1);
    if (cursor.next === cursor.node.children.length) {
      if (cursor.node.item) cursor.node.item.end = items.length;
      stack.pop();
      continue;
    }
    const node = cursor.node.children[cursor.next++];
    items.push(node.item);
    if (node.children) stack.push({node, next: 0});
  }
  return items;
}

async function* fileBlocks(peer, path, signal, options) {
  let buffer = new Uint8Array(blockSize);
  let length = 0;
  for await (const chunk of peer.readChunks(path, options)) {
    signal.throwIfAborted();
    for (let offset = 0; offset < chunk.length;) {
      const used = Math.min(chunk.length - offset, buffer.length - length);
      buffer.set(chunk.subarray(offset, offset + used), length);
      offset += used;
      length += used;
      if (length === buffer.length) {
        yield buffer;
        buffer = new Uint8Array(blockSize);
        length = 0;
      }
    }
  }
  if (length) yield buffer.subarray(0, length);
}

async function* exportBlocks(peer, path, signal, options) {
  try { yield* fileBlocks(peer, path, signal, options); }
  catch (error) {
    signal.throwIfAborted();
    throw new ExportReadError(error.message, {cause: error});
  }
}

// Use fixed-size block digests so recovery can verify a whole file with bounded I/O buffers.
async function fingerprint(hashes) {
  const blocks = await new Blob(hashes).arrayBuffer();
  return encodeBytes(new Uint8Array(await crypto.subtle.digest("SHA-256", blocks)));
}

async function matchesPending(peer, pending, signal, info) {
  if (info?.kind !== "file" || (info.size != null && info.size !== pending.size)) return false;
  const hashes = [];
  let size = 0;
  for await (const block of fileBlocks(peer, pending.target, signal)) {
    size += block.length;
    if (size > pending.size) return false;
    hashes.push(await crypto.subtle.digest("SHA-256", block));
  }
  return size === pending.size && await fingerprint(hashes) === pending.fingerprint;
}

function suggestedName(name, index, directory) {
  const dot = name.lastIndexOf(".");
  const extension = !directory && dot > 0 ? dot : name.length;
  return name.slice(0, extension) + " (" + index + ")" + name.slice(extension);
}

async function availablePath(target, directory, signal, reserved, stat) {
  const slash = target.lastIndexOf("/");
  const name = target.slice(slash + 1);
  for (let index = 1; ; index++) {
    signal.throwIfAborted();
    const path = target.slice(0, slash + 1) + suggestedName(name, index, directory);
    if (!reserved(path) && !await stat(path)) return path;
  }
}

function validCounts(counts) {
  return counts && Object.keys(emptyCounts()).every(key => Number.isSafeInteger(counts[key]) && counts[key] >= 0);
}

function validPending(pending, job) {
  checkTarget(pending.target, job);
  return Number.isSafeInteger(pending.size) && pending.size >= 0 && typeof pending.fingerprint === "string";
}

// A slow file can stay open while many later ones finish. Store consecutive
// completions as ranges, so the checkpoint stays small.
function completeIndex(ranges, index) {
  const result = [...ranges];
  const position = result.findIndex(([, end]) => end >= index);
  if (position === -1) result.push([index, index + 1]);
  else {
    const [start, end] = result[position];
    if (index + 1 < start) result.splice(position, 0, [index, index + 1]);
    else {
      const newEnd = Math.max(end, index + 1);
      if (result[position + 1]?.[0] === newEnd) {
        result.splice(position, 2, [Math.min(start, index), result[position + 1][1]]);
      } else result[position] = [Math.min(start, index), newEnd];
    }
  }
  return result;
}

function validateJob(job) {
  if (job?.format !== 1 || typeof job.id !== "string" || !/^[a-f0-9-]{36}$/.test(job.id) ||
      !["scan", "copy", "discard"].includes(job.phase) ||
      movePath(job.source) !== job.source || movePath(job.destination) !== job.destination ||
      !Number.isSafeInteger(job.next) || job.next < 0 || !Array.isArray(job.redirects) ||
      ![job.total, job.done, job.skipped].every(validCounts) ||
      (job.convertGoogleApps !== undefined && typeof job.convertGoogleApps !== "boolean") ||
      (job.batchContents !== undefined && typeof job.batchContents !== "boolean") ||
      (job.batchedFiles !== undefined && (!Number.isSafeInteger(job.batchedFiles) || job.batchedFiles < 0)) ||
      (job.exportErrors !== undefined && !Array.isArray(job.exportErrors)) ||
      (job.copyErrors !== undefined && !Array.isArray(job.copyErrors)) ||
      (job.scanParts != null && (!Number.isSafeInteger(job.scanParts) || job.scanParts < 0)) ||
      (job.timing != null && ![job.timing.scan, job.timing.copy, job.timing.uncertain ?? 0]
        .every(value => Number.isFinite(value) && value >= 0))) {
    throw new Error("Il database di FSmove non è valido.");
  }
  checkRoots(job.source, job.destination);
  if (job.pending && !validPending(job.pending, job)) throw new Error("Trasferimento salvato non valido.");
  if (job.target != null) checkTarget(job.target, job);
  for (const {relative, target, end} of job.redirects) {
    checkTarget(target, job);
    if (relative === "/" || movePath(relative) !== relative || !Number.isSafeInteger(end) || end <= job.next) {
      throw new Error("Cartella rinominata non valida nel database.");
    }
  }
  if (job.files != null) {
    if (typeof job.files !== "object" || Array.isArray(job.files)) throw new Error("Archivio trasferimenti non valido.");
    for (const [key, file] of Object.entries(job.files)) {
      const index = Number(key);
      if (!Number.isSafeInteger(index) || String(index) !== key || index < job.next ||
          !file || typeof file !== "object" || (file.done != null && typeof file.done !== "boolean") ||
          (file.done && index === job.next) ||
          (file.pending && !validPending(file.pending, job))) throw new Error("Trasferimento salvato non valido.");
      if (file.target != null) checkTarget(file.target, job);
    }
  }
  const completed = job.completed ?? [];
  let end = job.next;
  if (!Array.isArray(completed)) throw new Error("Archivio trasferimenti non valido.");
  for (const range of completed) {
    if (!Array.isArray(range) || range.length !== 2 || !range.every(Number.isSafeInteger) ||
        range[0] <= end || range[1] <= range[0]) throw new Error("Archivio trasferimenti non valido.");
    end = range[1];
  }
  // Older checkpoints persist individual out-of-order completions.
  job.completed = completed;
  for (const [index, file] of Object.entries(job.files ?? {})) {
    if (file.done) {
      job.completed = completeIndex(job.completed, Number(index));
      delete job.files[index];
    }
  }
  return job;
}

function validateInventory(items, job) {
  if (!Array.isArray(items) || job.next > items.length) throw new Error("Inventario FSmove non valido.");
  for (const index of Object.keys(job.files ?? {})) {
    if (items[index]?.kind !== "file") throw new Error("Trasferimento salvato senza file nell’inventario.");
  }
  for (const [start, end] of job.completed ?? []) {
    if (end > items.length) throw new Error("Trasferimento salvato senza file nell’inventario.");
    for (let index = start; index < end; index++) {
      if (items[index]?.kind !== "file") throw new Error("Trasferimento salvato senza file nell’inventario.");
    }
  }
  for (const [index, item] of items.entries()) {
    if (!item || item.relative === "/" || movePath(item.relative) !== item.relative ||
        !["directory", "file"].includes(item.kind) ||
        (item.mimeType != null && typeof item.mimeType !== "string") ||
        (item.revision != null && typeof item.revision !== "string") ||
        (item.createdAt != null && (typeof item.createdAt !== "string" || !Number.isFinite(Date.parse(item.createdAt)))) ||
        (item.size != null && (!Number.isSafeInteger(item.size) || item.size < 0)) ||
        (item.sourceSize != null && (!Number.isSafeInteger(item.sourceSize) || item.sourceSize < 0)) ||
        (item.kind === "directory" && (!Number.isSafeInteger(item.end) || item.end <= index || item.end > items.length))) {
      throw new Error("Elemento non valido nell’inventario FSmove.");
    }
    const source = item.sourceRelative ?? item.relative;
    if (source === "/" || movePath(source) !== source || within(under(job.source, source), moveDirectory) ||
        [item.entryIds, item.driveIds].some(ids => ids != null && (!Array.isArray(ids) ||
          ids.length > source.split("/").length - 1 || ids.some(id => typeof id !== "string" || !id))) ||
        item.driveIds?.length === 0) {
      throw new Error("Riferimento alla sorgente non valido nell’inventario FSmove.");
    }
    checkTarget(under(job.destination, item.relative), job);
  }
  return items;
}

export class FSmove {
  constructor(peer, {report, canOverwrite = () => false, checkMounts = () => {}, isOneDrive = () => false,
    clock = new MoveClock(), direct = false, resolveError} = {}) {
    this.peer = peer;
    this.report = report;
    this.canOverwrite = canOverwrite;
    this.checkMounts = checkMounts;
    this.isOneDrive = isOneDrive;
    this.job = null;
    this.clock = clock;
    this.running = false;
    this.direct = direct;
    this.resolveError = resolveError;
    this.metadata = direct ? {call: (method, params) => peer.call("copy_" + method, params)} : peer;
    this.fileUpdates = Promise.resolve();
  }

  elapsed() {
    return this.clock.elapsed();
  }

  async load() {
    try { this.job = validateJob(JSON.parse(decoder.decode(await this.peer.readFile(checkpoint)))); }
    catch (error) {
      if (error.name !== "FileNotFoundError") throw error;
      this.job = null;
    }
    if (this.job?.phase === "discard") await this.discard();
    this.clock.restore(this.job?.timing, this.running);
    return this.job;
  }

  async save(job) {
    const state = {...job, convertGoogleApps: job.convertGoogleApps !== false, timing: this.elapsed()};
    try { await this.peer.writeFile(checkpoint, encoder.encode(JSON.stringify(state))); }
    catch (error) {
      throw new CopyCheckpointError("Impossibile salvare il checkpoint · " + error.message, {cause: error});
    }
    this.job = state;
  }

  async create(source, destination, convertGoogleApps = true, batchContents = false) {
    source = movePath(source);
    destination = movePath(destination);
    checkRoots(source, destination);
    this.checkMounts(source, destination);
    await this.checkDirectories({source, destination});
    const existing = await statIfPresent(this.peer, moveDirectory);
    if (!existing) await this.peer.call("mkdir", {path: moveDirectory});
    else if (existing.kind !== "directory") throw new Error(moveDirectory + " deve essere una cartella.");
    if (!this.running) this.clock.restore();
    const job = {format: 1, id: crypto.randomUUID(), source, destination, phase: "scan",
      next: 0, total: emptyCounts(), done: emptyCounts(), skipped: emptyCounts(),
      redirects: [], pending: null, target: null, scanParts: 0, timing: this.elapsed(),
      convertGoogleApps: convertGoogleApps !== false, batchContents: batchContents === true, exportErrors: []};
    await this.peer.writeFile(checkpoint, encoder.encode(JSON.stringify(job)), {create_only: true});
    this.job = job;
  }

  async checkDirectories({source, destination}) {
    for (const path of [source, destination]) {
      if ((await statIfPresent(this.metadata, path))?.kind !== "directory") {
        throw new Error("Cartella VFS non disponibile: " + path);
      }
    }
  }

  copyLog() {
    const job = this.job;
    if (!job) return null;
    return {id: job.id, source: job.source, destination: job.destination,
      outcome: job.outcome ?? "incompleta", convertGoogleApps: job.convertGoogleApps !== false,
      batchContents: job.batchContents === true, batchedFiles: job.batchedFiles ?? 0,
      totals: job.total, copied: job.done, skipped: job.skipped, timing: this.elapsed(),
      exportErrors: job.exportErrors ?? [], copyErrors: job.copyErrors ?? []};
  }

  async discard(outcome = "interrotta") {
    if (!this.job) return;
    if (this.job.phase !== "discard") await this.save({...this.job, phase: "discard", outcome});
    const log = this.copyLog();
    await this.peer.writeFile(logPath(this.job.id), encoder.encode(JSON.stringify(log, null, 2)));
    await removeIfPresent(this.peer, inventoryPath(this.job.id));
    // The following uncommitted batch can be left behind if the worker is terminated.
    for (let part = 0; part <= (this.job.scanParts ?? -1); part++) {
      await removeIfPresent(this.peer, scanPath(this.job.id, part));
    }
    await removeIfPresent(this.peer, checkpoint);
    this.job = null;
    return log;
  }

  async advance(items, end, {skip = false, size, redirect, exportError} = {}) {
    const job = this.job;
    const counts = count(items, job.next, end);
    const total = {...job.total};
    if (size != null) {
      total.bytes += size - counts.bytes;
      total.unknown -= counts.unknown;
      counts.bytes = size;
      counts.unknown = 0;
    }
    const redirects = [...job.redirects, ...(redirect ? [redirect] : [])].filter(item => item.end > end);
    await this.save({...job, total, next: end, pending: null, target: null, redirects,
      done: skip ? job.done : addCounts(job.done, counts),
      skipped: skip ? addCounts(job.skipped, counts) : job.skipped,
      exportErrors: exportError ? [...(job.exportErrors ?? []), exportError] : job.exportErrors});
  }

  targetFor(item, index) {
    const job = this.job;
    const redirect = job.redirects.findLast(entry => within(item.relative, entry.relative));
    const path = redirect ? redirect.target + item.relative.slice(redirect.relative.length)
      : under(job.destination, item.relative);
    return checkTarget(job.files?.[index]?.target ?? (index === job.next ? job.target : null) ?? path, job);
  }

  compatibleTarget(path, directory) {
    const slash = path.lastIndexOf("/");
    const parent = path.slice(0, slash) || "/";
    return checkTarget(childPath(parent, destinationName(parent, path.slice(slash + 1), directory, this.isOneDrive)),
      this.job);
  }

  async preserveCreationTime(path, item) {
    try { await this.peer.call("set_created_at", {path, created_at: item.createdAt}); }
    catch { /* Older or unsupported backends keep their assigned timestamp. */ }
  }

  async copyFile({source, target, item, before, format, existing, signal, progress, onPending}) {
    const options = {entry_ids: item.entryIds};
    const transfer_id = crypto.randomUUID();
    const hashes = [];
    let size = 0;
    try {
      signal.throwIfAborted();
      const {chunk_size} = await this.peer.call("open_write", {path: target, transfer_id,
        create_only: !existing, version: existing?.version});
      if (!Number.isSafeInteger(chunk_size) || chunk_size < 1) throw new Error("Blocco di scrittura non valido.");
      const blocks = format ? exportBlocks(this.peer, source, signal, {...options, export_mime_type: format.mime})
        : fileBlocks(this.peer, source, signal, options);
      for await (const block of blocks) {
        hashes.push(await crypto.subtle.digest("SHA-256", block));
        for (let offset = 0; offset < block.length; offset += chunk_size) {
          signal.throwIfAborted();
          const part = block.subarray(offset, offset + chunk_size);
          const receipt = await this.peer.call("write_chunk", {transfer_id, offset: size, data_b64: encodeBytes(part)});
          size += part.length;
          if (receipt.offset !== size) throw new Error("Blocco di scrittura non confermato.");
          progress(size, 0);
        }
      }
      signal.throwIfAborted();
      const after = await this.peer.call("stat", {path: source, ...options});
      if (after.kind !== "file" || before.version !== after.version || before.mime_type !== after.mime_type ||
          before.size !== after.size || (!format && after.size != null && after.size !== size)) {
        throw new Error("La sorgente è cambiata durante la lettura: " + source);
      }
      const pending = {target, size, fingerprint: await fingerprint(hashes)};
      signal.throwIfAborted();
      await onPending(pending);
      signal.throwIfAborted();
      try { await this.peer.call("finish_write", {transfer_id, size}); }
      catch (error) {
        error.copyOperation ??= "write";
        error.destinationConflict = ["FileExistsError", "IsADirectoryError", "ConflictError"].includes(error.name);
        throw error;
      }
      progress(size, size);
      return {size};
    } finally {
      await this.peer.call("close_transfer", {transfer_id});
    }
  }

  async copyDirect({source, target, item, before, format, existing, optimistic, signal, progress, onPending}) {
    const transfer_id = crypto.randomUUID();
    const {kind, size, version, mime_type, revision} = before;
    const peer = this.peer;
    async function wait(expected, interruptible) {
      while (true) {
        if (interruptible) signal.throwIfAborted();
        const status = await peer.call("copy_poll", {transfer_id});
        progress(status.bytes, status.uploaded ?? (status.state === "done" ? status.bytes : 0));
        if (status.state === "failed") {
          const error = new FsError(status.error.kind, status.error.message);
          error.copyOperation = status.error.operation;
          throw error;
        }
        if (status.state === expected) return status;
      }
    }

    try {
      signal.throwIfAborted();
      await peer.call("copy_start", {transfer_id, source, target, before: {kind, size, version, mime_type, revision},
        entry_ids: item.driveIds ?? item.entryIds, export_mime_type: format?.mime,
        create_only: !existing, version: existing?.version, created_at: item.createdAt,
        batch_contents: this.job.batchContents === true, optimistic});
      const {ready} = await wait("ready", true);
      signal.throwIfAborted();
      if (!validPending(ready, this.job) || ready.target !== target) throw new Error("Trasferimento non valido.");
      await onPending(ready);
      signal.throwIfAborted();
      try {
        await peer.call("copy_commit", {transfer_id});
        const status = await wait("done", false);
        return {size: ready.size, batched: status.batched === true};
      } catch (error) {
        error.copyOperation ??= "write";
        error.destinationConflict = ["FileExistsError", "IsADirectoryError", "ConflictError",
          "CopyCommitUncertain"].includes(error.name);
        throw error;
      }
    } finally {
      // The service cancels staging and waits for any final commit already sent to the provider.
      await peer.call("copy_close", {transfer_id});
    }
  }

  updateFile(index, update, completion) {
    const write = this.fileUpdates.then(async () => {
      const job = this.job;
      const files = {...job.files};
      files[index] = {...files[index], ...update};
      if (!completion) return this.save({...job, files});

      const {item, size, skip, exportError, copyError, batched} = completion;
      const counts = emptyCounts();
      countItem(counts, item);
      const total = {...job.total};
      if (size != null) {
        total.bytes += size - counts.bytes;
        total.unknown -= counts.unknown;
        counts.bytes = size;
        counts.unknown = 0;
      }
      delete files[index];
      const completed = completeIndex(job.completed ?? [], index);
      let next = job.next;
      if (completed[0][0] === next) next = completed.shift()[1];
      await this.save({...job, files, completed, next, total, target: next === job.next ? job.target : null,
        redirects: job.redirects.filter(item => item.end > next),
        done: skip ? job.done : addCounts(job.done, counts),
        skipped: skip ? addCounts(job.skipped, counts) : job.skipped,
        batchedFiles: batched ? (job.batchedFiles ?? 0) + 1 : job.batchedFiles,
        exportErrors: exportError ? [...(job.exportErrors ?? []), exportError] : job.exportErrors,
        copyErrors: copyError ? [...(job.copyErrors ?? []), copyError] : job.copyErrors});
    });
    this.fileUpdates = write.catch(() => {});
    return write;
  }

  async destinationEntry(path) {
    if (!this.direct || !this.isOneDrive(path)) return statIfPresent(this.metadata, path);
    try { return await this.metadata.call("stat", {path, target_lookup: true}); }
    catch (error) {
      if (error.name === "FileNotFoundError") return null;
      throw error;
    }
  }

  async planItem(item, index, signal, resolveConflict, reserved, drain = async () => {}) {
    const job = this.job;
    const directory = item.kind === "directory";
    const source = under(job.source, item.sourceRelative ?? item.relative);
    const originalTarget = this.targetFor(item, index);
    let target = originalTarget;
    let before;
    let format;
    let mime;
    if (!directory) {
      if (job.convertGoogleApps === false && isGoogleApp(item.mimeType)) return {source, skip: true};
      // The service validates inventoried IDs and revisions before opening the file.
      before = this.direct && item.driveIds ? {kind: item.kind, size: item.sourceSize ?? item.size, version: item.version,
        mime_type: item.mimeType, revision: item.revision}
        : await fileOperation({source, target}, "source_metadata",
          () => this.metadata.call("stat", {path: source, entry_ids: item.entryIds}));
      mime = before.mime_type;
      const changed = [
        ["tipo", "file", before.kind], ["versione", item.version, before.version],
        ["revisione", item.revision, before.revision], ["dimensione", item.size, before.size],
        ["tipo MIME", item.mimeType, mime],
      ].filter(([, saved, current]) => saved != null && saved !== current).map(([field]) => field);
      if (changed.length) {
        const error = new FsError("ConflictError", "Metadati della sorgente cambiati (" + changed.join(", ") + ")");
        throw new CopyFileError(error, {source, target}, "source_metadata");
      }
      if (isGoogleApp(mime)) {
        if (job.convertGoogleApps === false) return {source, skip: true};
        format = googleOfficeFormats.get(mime);
        if (!format) return {source, skip: true, exportError: {source, target, mime,
          message: "Nessun formato di esportazione MS Office disponibile."}};
        target = checkTarget(officeName(target, format), job);
      }
    }
    target = this.compatibleTarget(target, directory);
    const normalized = target !== originalTarget;
    const optimistic = this.direct && this.isOneDrive(target);
    const destinationCheck = run => fileOperation({source, target}, "destination_metadata", run);
    let existing = optimistic ? this.destinationConflicts.get(target) ?? null
      : await destinationCheck(() => this.destinationEntry(target));
    signal.throwIfAborted();
    const claimed = reserved(target);
    let renamed = false;
    if (claimed || (existing && !(directory && existing.kind === "directory" && !normalized))) {
      const overwrite = !claimed && !directory && existing.kind === "file" && existing.version != null &&
        this.canOverwrite(target);
      await drain();
      signal.throwIfAborted();
      this.clock.stop();
      const decision = await resolveConflict({target, overwrite, directory}, signal);
      signal.throwIfAborted();
      this.clock.start("copy");
      if (decision === "skip") return {source, skip: true};
      if (decision === "rename") {
        target = checkTarget(await destinationCheck(
          () => availablePath(target, directory, signal, reserved, path => this.destinationEntry(path))), job);
        if (directory) await this.save({...this.job, target});
        else await this.updateFile(index, {target});
        existing = null;
        renamed = true;
      } else if (decision !== "overwrite" || !overwrite) {
        throw new Error("Scelta di conflitto non valida.");
      }
    }
    const redirect = directory && (renamed || job.target || normalized)
      ? {relative: item.relative, target, end: item.end} : null;
    return {source, target, existing, redirect, before, format, mime, optimistic};
  }

  async transferItem(plan, signal, report) {
    const {index, item, source, target, format, mime} = plan;
    try {
      const copy = this.direct ? this.copyDirect : this.copyFile;
      const {size, batched} = await copy.call(this, {...plan, signal,
        progress: (prepared, uploaded) => {
          if (prepared === plan.prepared && uploaded === plan.uploaded) return;
          if (this.isOneDrive(target)) this.oneDriveWritten += uploaded - plan.uploaded;
          plan.prepared = prepared;
          plan.uploaded = uploaded;
          report(source);
        },
        onPending: async pending => {
          plan.checkpoint = true;
          report(source);
          try {
            await this.updateFile(index, {pending});
          } finally {
            plan.checkpoint = false;
            report(source);
          }
        }});
      if (!this.direct) await this.preserveCreationTime(target, item);
      await this.updateFile(index, {}, {item, size, batched});
    } catch (error) {
      if (error instanceof ExportReadError || error.name === "DriveExportError") {
        signal.throwIfAborted();
        await this.updateFile(index, {}, {item, skip: true, exportError: {source, target, mime,
          format: format.mime, error: error.cause?.name ?? error.name, message: error.message}});
      } else if (!signal.aborted && (error.destinationConflict || error.name === "FileExistsError")) {
        const existing = await fileOperation(plan, "verify_destination", () => plan.optimistic
          ? this.destinationEntry(target) : statIfPresent(this.peer, target));
        if (!existing) throw new CopyFileError(error, plan, "transfer");
        const pending = this.job.files?.[index]?.pending;
        if (pending && await fileOperation(plan, "verify_destination",
          () => matchesPending(this.peer, pending, signal, existing))) {
          await this.preserveCreationTime(target, item);
          await this.updateFile(index, {}, {item, size: pending.size});
        } else {
          if (plan.optimistic) this.destinationConflicts.set(target, existing);
          await this.updateFile(index, {pending: null});
          return "retry";
        }
      } else if (error instanceof CopyCheckpointError) throw error;
      else throw new CopyFileError(error, plan, "transfer");
    }
  }

  async copyQueue(items, signal, resolveConflict) {
    const running = new Map();
    const targets = new Set();
    const key = path => this.isOneDrive(path) ? path.toLowerCase() : path;
    const reserved = path => targets.has(key(path));
    const tasks = () => [...running.values()].map(plan => plan.task);
    const replan = Symbol();
    const failedFiles = [];
    let failure;
    let retry = false;
    const interrupted = () => failure || retry || failedFiles.length > 0;
    function recordFailure(error, index) {
      if (error instanceof CopyFileError) failedFiles.push({error, index});
      else if (error !== replan) failure ??= error;
    }
    const waitForSlot = async size => {
      while (!interrupted()) {
        signal.throwIfAborted();
        const limit = this.direct ? await this.peer.call("copy_limit", {size: size ?? null}) : 1;
        if (running.size < limit) return;
        await Promise.race(tasks());
      }
    };
    const report = current => {
      const job = this.job;
      const active = [...running.values()].filter(plan => plan.index >= job.next &&
        !job.completed?.some(([start, end]) => plan.index >= start && plan.index < end));
      let prepared = 0, uploaded = 0, uploadedKnown = 0, fraction = 0, waitingCheckpoint = 0;
      for (const plan of active) {
        uploaded += plan.uploaded;
        if (!plan.format && plan.item.size != null) uploadedKnown += plan.uploaded;
        prepared += plan.prepared - plan.uploaded;
        if (plan.checkpoint) waitingCheckpoint++;
        const size = plan.format ? plan.prepared : plan.item.size;
        if (size) fraction += Math.min(plan.uploaded / size, .99);
      }
      this.report({phase: "copy", job, entries: items.length, current, uploaded, uploadedKnown, prepared,
        waitingCheckpoint, fraction, oneDriveRate: this.oneDriveRate(), fileRate: this.fileRate()});
    };

    let index = this.job.next;
    try {
      while (!interrupted() && items[index]?.kind === "file") {
        signal.throwIfAborted();
        if (index < this.job.next || this.job.completed?.some(([start, end]) => index >= start && index < end)) {
          index++;
          continue;
        }
        const item = items[index];
        const file = this.job.files?.[index];
        if (file?.pending) {
          const {pending} = file;
          const location = {source: under(this.job.source, item.sourceRelative ?? item.relative), target: pending.target};
          if (pending.target === this.compatibleTarget(pending.target, false) &&
              await fileOperation(location, "verify_destination", async () =>
                matchesPending(this.peer, pending, signal, await this.destinationEntry(pending.target)))) {
            await this.preserveCreationTime(pending.target, item);
            await this.updateFile(index++, {}, {item, size: pending.size});
            continue;
          }
          await this.updateFile(index, {pending: null});
        }
        const plan = await this.planItem(item, index, signal, resolveConflict, reserved, async () => {
          await Promise.all(tasks());
          if (interrupted()) throw replan;
        });
        if (interrupted()) break;
        signal.throwIfAborted();
        if (plan.skip) {
          await this.updateFile(index++, {}, {...plan, item});
          report(plan.source);
          continue;
        }
        await waitForSlot(plan.format ? null : plan.before.size);
        signal.throwIfAborted();
        if (interrupted()) break;
        Object.assign(plan, {index, item, prepared: 0, uploaded: 0});
        const targetKey = key(plan.target);
        targets.add(targetKey);
        running.set(index, plan);
        report(plan.source);
        plan.task = this.transferItem(plan, signal, report).then(result => {
          if (result === "retry") retry = true;
        }).catch(error => {
          recordFailure(error, plan.index);
        }).finally(() => {
          targets.delete(targetKey);
          running.delete(plan.index);
          report(plan.source);
        });
        index++;
      }
    } catch (error) {
      recordFailure(error, index);
    } finally {
      await Promise.all(tasks());
    }
    signal.throwIfAborted();
    if (failure) throw failure;
    // Let in-flight writes settle before asking the user about a failed file.
    for (const {error, index} of failedFiles.sort((a, b) => a.index - b.index)) {
      if (!this.resolveError) throw error;
      report(error.problem.source);
      this.clock.stop();
      const decision = await this.resolveError({problem: error.problem}, signal);
      signal.throwIfAborted();
      if (decision !== "skip") throw error;
      this.clock.start("copy");
      await this.updateFile(index, {}, {item: items[index], skip: true, copyError: error.problem});
      report(error.problem.source);
    }
  }

  oneDriveRate() {
    if (!this.oneDriveWritten) return 0;
    const milliseconds = this.elapsed().copy - this.initialCopyTime;
    return milliseconds > 0 ? this.oneDriveWritten * 1000 / milliseconds : 0;
  }

  fileRate() {
    const milliseconds = this.elapsed().copy - this.initialCopyTime;
    return milliseconds > 0 ? (this.job.done.files - this.initialCopiedFiles) * 1000 / milliseconds : 0;
  }

  async run(signal, resolveConflict, paths) {
    if (this.running) throw new Error("Una copia è già in corso.");
    this.running = true;
    this.destinationConflicts = new Map();
    this.oneDriveWritten = 0;
    this.clock.restore();
    this.clock.start(this.job?.phase === "copy" ? "copy" : "scan");
    try {
      if (!await this.load()) {
        this.clock.start("scan");
        if (!paths) throw new Error("Nessuna copia da avviare.");
        signal.throwIfAborted();
        await this.create(paths.source, paths.destination, paths.convertGoogleApps, paths.batchContents);
      }
      this.clock.start(this.job.phase);
      this.initialCopyTime = this.elapsed().copy;
      this.initialCopiedFiles = this.job.done.files;
      const result = await this.runJob(signal, resolveConflict);
      return {...result, timing: this.elapsed()};
    } catch (error) {
      this.clock.stop();
      if (error === signal.reason && this.job && this.job.phase !== "discard") await this.save(this.job);
      throw error;
    } finally {
      this.clock.stop();
      try {
        if (this.direct) await this.peer.call("copy_end");
      } finally {
        this.running = false;
      }
    }
  }

  async runJob(signal, resolveConflict) {
    const {peer, job, report} = this;
    this.checkMounts(job.source, job.destination);
    await this.checkDirectories(job);
    signal.throwIfAborted();
    let items;
    if (job.phase === "scan") {
      items = validateInventory(await listTree(peer, job, signal, metrics => {
        report({phase: "scan", job, ...metrics});
      }, (scanParts, total) => {
        return this.save({...this.job, scanParts, total});
      }, this.isOneDrive, this.direct), job);
      signal.throwIfAborted();
      await peer.writeFile(inventoryPath(job.id), encoder.encode(JSON.stringify(items)));
      await this.save({...this.job, phase: "copy", total: count(items)});
      this.clock.start("copy");
    } else {
      items = validateInventory(JSON.parse(decoder.decode(await peer.readFile(inventoryPath(job.id)))), job);
    }
    if (this.job.pending) {
      signal.throwIfAborted();
      const {pending, next, files} = this.job;
      if (items[next]?.kind !== "file") throw new Error("Trasferimento salvato senza file nell’inventario.");
      await this.save({...this.job, pending: null, files: {...files, [next]: {...files?.[next], pending}}});
    }

    while (this.job.next < items.length) {
      signal.throwIfAborted();
      const index = this.job.next;
      const item = items[index];
      if (item.kind === "file") {
        await this.copyQueue(items, signal, resolveConflict);
      } else {
        const plan = await this.planItem(item, index, signal, resolveConflict, () => false);
        report({phase: "copy", job: this.job, entries: items.length, current: plan.source});
        if (plan.skip) {
          await this.advance(items, item.end, {skip: true});
          continue;
        }
        const {target, existing, redirect, optimistic} = plan;
        try {
          if (!existing) {
            await this.metadata.call("mkdir", {path: target, created_at: item.createdAt,
              ...(optimistic ? {optimistic} : {})});
            if (!this.direct) await this.preserveCreationTime(target, item);
          }
        } catch (error) {
          if (error.name !== "FileExistsError") throw error;
          const current = optimistic ? await this.destinationEntry(target) : await statIfPresent(peer, target);
          if (!current) throw error;
          if (optimistic) this.destinationConflicts.set(target, current);
          continue;
        }
        await this.advance(items, index + 1, {redirect});
      }
    }
    signal.throwIfAborted();
    const result = this.job;
    report({phase: "copy", job: result, entries: items.length, current: "Completato",
      oneDriveRate: this.oneDriveRate(), fileRate: this.fileRate()});
    const log = await this.discard("completata");
    return {...result, log};
  }
}
