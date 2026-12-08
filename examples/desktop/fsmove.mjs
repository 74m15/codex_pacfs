import {encodeBytes} from "../../pacfs/browser/rpc.mjs";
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

async function listTree(peer, job, signal, report, checkpointBatch, isOneDrive) {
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
      const folders = batch.map(({path, item}) => ({path, entry_ids: item?.entryIds}));
      listings = folders.length === 1 ? [await peer.call("list", folders[0])]
        : await peer.call("list_many", {folders});
    }
    signal.throwIfAborted();

    for (const [index, frame] of batch.entries()) {
      const parent = frame.item ? under(job.destination, frame.item.relative) : job.destination;
      for (const {name, targetName, kind, size, version, entry_id, mime_type} of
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
        const sourceRelative = path.slice(source === "/" ? 0 : source.length);
        if (sourceRelative !== relative) item.sourceRelative = sourceRelative;
        if (entry_id != null) item.entryIds = [...(frame.item?.entryIds ?? []), entry_id];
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

async function matchesPending(peer, pending, signal) {
  const info = await statIfPresent(peer, pending.target);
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

async function availablePath(peer, target, directory, signal) {
  const slash = target.lastIndexOf("/");
  const name = target.slice(slash + 1);
  for (let index = 1; ; index++) {
    signal.throwIfAborted();
    const path = target.slice(0, slash + 1) + suggestedName(name, index, directory);
    if (!await statIfPresent(peer, path)) return path;
  }
}

function validCounts(counts) {
  return counts && Object.keys(emptyCounts()).every(key => Number.isSafeInteger(counts[key]) && counts[key] >= 0);
}

function validateJob(job) {
  if (job?.format !== 1 || typeof job.id !== "string" || !/^[a-f0-9-]{36}$/.test(job.id) ||
      !["scan", "copy", "discard"].includes(job.phase) ||
      movePath(job.source) !== job.source || movePath(job.destination) !== job.destination ||
      !Number.isSafeInteger(job.next) || job.next < 0 || !Array.isArray(job.redirects) ||
      ![job.total, job.done, job.skipped].every(validCounts) ||
      (job.convertGoogleApps !== undefined && typeof job.convertGoogleApps !== "boolean") ||
      (job.exportErrors !== undefined && !Array.isArray(job.exportErrors)) ||
      (job.scanParts != null && (!Number.isSafeInteger(job.scanParts) || job.scanParts < 0)) ||
      (job.timing != null && ![job.timing.scan, job.timing.copy, job.timing.uncertain ?? 0]
        .every(value => Number.isFinite(value) && value >= 0))) {
    throw new Error("Il database di FSmove non è valido.");
  }
  checkRoots(job.source, job.destination);
  if (job.pending) {
    checkTarget(job.pending.target, job);
    if (!Number.isSafeInteger(job.pending.size) || job.pending.size < 0 ||
        typeof job.pending.fingerprint !== "string") throw new Error("Trasferimento salvato non valido.");
  }
  if (job.target != null) checkTarget(job.target, job);
  for (const {relative, target, end} of job.redirects) {
    checkTarget(target, job);
    if (relative === "/" || movePath(relative) !== relative || !Number.isSafeInteger(end) || end <= job.next) {
      throw new Error("Cartella rinominata non valida nel database.");
    }
  }
  return job;
}

function validateInventory(items, job) {
  if (!Array.isArray(items) || job.next > items.length) throw new Error("Inventario FSmove non valido.");
  for (const [index, item] of items.entries()) {
    if (!item || item.relative === "/" || movePath(item.relative) !== item.relative ||
        !["directory", "file"].includes(item.kind) ||
        (item.mimeType != null && typeof item.mimeType !== "string") ||
        (item.size != null && (!Number.isSafeInteger(item.size) || item.size < 0)) ||
        (item.kind === "directory" && (!Number.isSafeInteger(item.end) || item.end <= index || item.end > items.length))) {
      throw new Error("Elemento non valido nell’inventario FSmove.");
    }
    const source = item.sourceRelative ?? item.relative;
    if (source === "/" || movePath(source) !== source || within(under(job.source, source), moveDirectory) ||
        (item.entryIds != null && (!Array.isArray(item.entryIds) ||
          item.entryIds.length > source.split("/").length - 1 ||
          item.entryIds.some(id => typeof id !== "string" || !id)))) {
      throw new Error("Riferimento alla sorgente non valido nell’inventario FSmove.");
    }
    checkTarget(under(job.destination, item.relative), job);
  }
  return items;
}

export class FSmove {
  constructor(peer, {report, canOverwrite = () => false, checkMounts = () => {}, isOneDrive = () => false,
    clock = new MoveClock()}) {
    this.peer = peer;
    this.report = report;
    this.canOverwrite = canOverwrite;
    this.checkMounts = checkMounts;
    this.isOneDrive = isOneDrive;
    this.job = null;
    this.clock = clock;
    this.running = false;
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
    await this.peer.writeFile(checkpoint, encoder.encode(JSON.stringify(state)));
    this.job = state;
  }

  async create(source, destination, convertGoogleApps = true) {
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
      convertGoogleApps: convertGoogleApps !== false, exportErrors: []};
    await this.peer.writeFile(checkpoint, encoder.encode(JSON.stringify(job)), {create_only: true});
    this.job = job;
  }

  async checkDirectories({source, destination}) {
    for (const path of [source, destination]) {
      if ((await statIfPresent(this.peer, path))?.kind !== "directory") {
        throw new Error("Cartella VFS non disponibile: " + path);
      }
    }
  }

  copyLog() {
    const job = this.job;
    if (!job) return null;
    return {id: job.id, source: job.source, destination: job.destination,
      outcome: job.outcome ?? "incompleta", convertGoogleApps: job.convertGoogleApps !== false,
      totals: job.total, copied: job.done, skipped: job.skipped, timing: this.elapsed(),
      exportErrors: job.exportErrors ?? []};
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

  targetFor(item) {
    const job = this.job;
    const redirect = job.redirects.findLast(entry => within(item.relative, entry.relative));
    const path = redirect ? redirect.target + item.relative.slice(redirect.relative.length)
      : under(job.destination, item.relative);
    return checkTarget(job.target ?? path, job);
  }

  compatibleTarget(path, directory) {
    const slash = path.lastIndexOf("/");
    const parent = path.slice(0, slash) || "/";
    return checkTarget(childPath(parent, destinationName(parent, path.slice(slash + 1), directory, this.isOneDrive)),
      this.job);
  }

  async copyFile({source, target, item, before, format, existing, signal, reportBytes}) {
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
          reportBytes(size);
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
      await this.save({...this.job, pending});
      signal.throwIfAborted();
      try { await this.peer.call("finish_write", {transfer_id, size}); }
      catch (error) {
        error.destinationConflict = ["FileExistsError", "IsADirectoryError", "ConflictError"].includes(error.name);
        throw error;
      }
      return size;
    } finally {
      await this.peer.call("close_transfer", {transfer_id});
    }
  }

  async run(signal, resolveConflict, paths) {
    if (this.running) throw new Error("Una copia è già in corso.");
    this.running = true;
    this.clock.restore();
    this.clock.start(this.job?.phase === "copy" ? "copy" : "scan");
    try {
      if (!await this.load()) {
        this.clock.start("scan");
        if (!paths) throw new Error("Nessuna copia da avviare.");
        signal.throwIfAborted();
        await this.create(paths.source, paths.destination, paths.convertGoogleApps);
      }
      this.clock.start(this.job.phase);
      const result = await this.runJob(signal, resolveConflict);
      return {...result, timing: this.elapsed()};
    } catch (error) {
      this.clock.stop();
      if (error === signal.reason && this.job && this.job.phase !== "discard") await this.save(this.job);
      throw error;
    } finally {
      this.clock.stop();
      this.running = false;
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
      }, this.isOneDrive), job);
      signal.throwIfAborted();
      await peer.writeFile(inventoryPath(job.id), encoder.encode(JSON.stringify(items)));
      await this.save({...this.job, phase: "copy", total: count(items)});
      this.clock.start("copy");
    } else {
      items = validateInventory(JSON.parse(decoder.decode(await peer.readFile(inventoryPath(job.id)))), job);
    }
    if (this.job.pending) {
      signal.throwIfAborted();
      const {pending} = this.job;
      report({phase: "copy", job: this.job, entries: items.length, current: pending.target});
      if (items[this.job.next]?.kind !== "file") throw new Error("Trasferimento salvato senza file nell’inventario.");
      if (pending.target === this.compatibleTarget(pending.target, false) && await matchesPending(peer, pending, signal)) {
        await this.advance(items, this.job.next + 1, {size: pending.size});
      } else {
        await this.save({...this.job, pending: null});
      }
    }

    while (this.job.next < items.length) {
      signal.throwIfAborted();
      const index = this.job.next;
      const item = items[index];
      const directory = item.kind === "directory";
      const source = under(job.source, item.sourceRelative ?? item.relative);
      const originalTarget = this.targetFor(item);
      let target = originalTarget;
      let before;
      let format;
      let mime;
      const progress = (bytes = 0) => report({phase: "copy", job: this.job, entries: items.length,
        current: source, bytes, size: format ? null : item.size});
      progress();
      if (!directory) {
        if (job.convertGoogleApps === false && isGoogleApp(item.mimeType)) {
          await this.advance(items, index + 1, {skip: true});
          continue;
        }
        // A stat also supplies MIME metadata missing from inventories saved by older versions.
        before = await peer.call("stat", {path: source, entry_ids: item.entryIds});
        mime = before.mime_type;
        if (before.kind !== "file" || (item.version != null && before.version !== item.version) ||
            (item.size != null && before.size !== item.size) || (item.mimeType != null && item.mimeType !== mime)) {
          throw new Error("La sorgente è cambiata: " + source);
        }
        if (isGoogleApp(mime)) {
          if (job.convertGoogleApps === false) {
            await this.advance(items, index + 1, {skip: true});
            continue;
          }
          format = googleOfficeFormats.get(mime);
          if (!format) {
            await this.advance(items, index + 1, {skip: true, exportError: {source, target, mime,
              message: "Nessun formato di esportazione MS Office disponibile."}});
            continue;
          }
          target = checkTarget(officeName(target, format), job);
        }
      }
      target = this.compatibleTarget(target, directory);
      const normalized = target !== originalTarget;
      let existing = await statIfPresent(peer, target);
      signal.throwIfAborted();
      if (existing && !(directory && existing.kind === "directory" && !normalized)) {
        const overwrite = !directory && existing.kind === "file" && existing.version != null &&
          this.canOverwrite(target);
        this.clock.stop();
        const decision = await resolveConflict({target, overwrite}, signal);
        signal.throwIfAborted();
        this.clock.start("copy");
        if (decision === "skip") {
          await this.advance(items, directory ? item.end : index + 1, {skip: true});
          continue;
        }
        if (decision === "rename") {
          target = checkTarget(await availablePath(peer, target, directory, signal), this.job);
          await this.save({...this.job, target});
          existing = null;
        } else if (decision !== "overwrite" || !overwrite) {
          throw new Error("Scelta di conflitto non valida.");
        }
      }
      signal.throwIfAborted();
      try {
        if (directory) {
          if (!existing) await peer.call("mkdir", {path: target});
          const redirect = (this.job.target || normalized) ? {relative: item.relative, target, end: item.end} : null;
          await this.advance(items, index + 1, {redirect});
        } else {
          const size = await this.copyFile({source, target, item, before, format, existing, signal,
            reportBytes: progress});
          await this.advance(items, index + 1, {size});
        }
      } catch (error) {
        if (error instanceof ExportReadError && !signal.aborted) {
          await this.advance(items, index + 1, {skip: true, exportError: {source, target, mime,
            format: format.mime, error: error.cause?.name, message: error.message}});
          continue;
        }
        // Re-read the destination before asking about a conflict that appeared during a write.
        if (signal.aborted || !(error.destinationConflict || (directory && error.name === "FileExistsError")) ||
            !await statIfPresent(peer, target)) throw error;
        if (this.job.pending && await matchesPending(peer, this.job.pending, signal)) {
          await this.advance(items, index + 1, {size: this.job.pending.size});
        } else if (this.job.pending) {
          await this.save({...this.job, pending: null});
        }
      }
    }
    signal.throwIfAborted();
    const result = this.job;
    report({phase: "copy", job: result, entries: items.length, current: "Completato"});
    const log = await this.discard("completata");
    return {...result, log};
  }
}
