import {encodeBytes} from "../../pacfs/browser/rpc.mjs";

const zipURL = new URL("../../dist/desktop/vendor/zip.mjs", import.meta.url);
const zipOptions = {useWebWorkers: false};

async function loadZip() {
  try { return await import(zipURL); }
  catch (error) {
    throw new Error("Supporto ZIP assente. Esegui python -m examples.desktop.prepare.", {cause: error});
  }
}

export function childPath(parent, name) {
  if (!name || name === "." || name === ".." || /[/\\\0]/.test(name)) {
    throw new Error("Nome di file non valido: " + name);
  }
  return (parent === "/" ? "" : parent) + "/" + name;
}

export function filesFromInput(files) {
  const sources = new Map();
  for (const file of files) {
    const parts = (file.webkitRelativePath || file.name).split("/");
    let localPath = "";
    for (const part of parts.slice(0, -1)) {
      localPath = childPath(localPath || "/", part);
      sources.set(localPath, {path: localPath, directory: true});
    }
    localPath = childPath(localPath || "/", parts.at(-1));
    sources.set(localPath, {path: localPath, file});
  }
  return [...sources.values()];
}

export async function* filesFromFolder(handle, path = childPath("/", handle.name)) {
  yield {path, directory: true};
  for await (const entry of handle.values()) {
    const target = childPath(path, entry.name);
    if (entry.kind === "directory") yield* filesFromFolder(entry, target);
    else yield {path: target, file: await entry.getFile()};
  }
}

async function* filesFromEntry(entry, path = childPath("/", entry.name)) {
  if (entry.isFile) {
    yield {path, file: await new Promise((resolve, reject) => entry.file(resolve, reject))};
    return;
  }
  yield {path, directory: true};
  const reader = entry.createReader();
  while (true) {
    const entries = await new Promise((resolve, reject) => reader.readEntries(resolve, reject));
    if (!entries.length) return;
    for (const child of entries) yield* filesFromEntry(child, childPath(path, child.name));
  }
}

export async function filesFromDrop(items, files) {
  const entries = [...items].filter(item => item.kind === "file").map(item => item.webkitGetAsEntry?.());
  if (!entries.length || entries.some(entry => !entry)) return filesFromInput(files);
  const sources = [];
  for (const entry of entries) {
    for await (const source of filesFromEntry(entry)) sources.push(source);
  }
  return sources;
}

async function makeFolder(peer, path) {
  try { await peer.call("mkdir", {path}); }
  catch (error) {
    if (error.name !== "FileExistsError" ||
        (await peer.call("stat", {path})).kind !== "directory") throw error;
  }
}

async function putFile(peer, path, write, size, progress) {
  const {transfer_id, chunk_size} = await peer.call("open_write", {path, create_only: true});
  let offset = 0;
  try {
    await write(new WritableStream({
      async write(bytes) {
        if (offset + bytes.length > size) throw new Error("Dimensione del file superiore a quella dichiarata");
        for (let start = 0; start < bytes.length; start += chunk_size) {
          const chunk = bytes.subarray(start, start + chunk_size);
          await peer.call("write_chunk", {transfer_id, offset, data_b64: encodeBytes(chunk)});
          offset += chunk.length;
          progress(offset);
        }
      },
    }));
    if (offset !== size) throw new Error("Dimensione del file diversa da quella dichiarata");
    await peer.call("finish_write", {transfer_id, size: offset});
  } finally {
    await peer.call("close_transfer", {transfer_id}).catch(() => {});
  }
}

export function archiveParts(filename) {
  if (/^[A-Z]:/i.test(filename)) throw new Error("Percorso ZIP assoluto: " + filename);
  const parts = filename.replace(/\/$/, "").split("/");
  for (const part of parts) childPath("/", part);
  return parts;
}

async function unpack(peer, target, file, progress) {
  const {ZipReader, BlobReader} = await loadZip();
  const reader = new ZipReader(new BlobReader(file), zipOptions);
  try {
    const entries = [];
    let total = 0;
    for await (const entry of reader.getEntriesGenerator()) {
      const parts = archiveParts(entry.filename);
      if (entry.encrypted || ((entry.externalFileAttributes >>> 16) & 0o170000) === 0o120000) {
        throw new Error("Lo ZIP contiene file cifrati o link simbolici.");
      }
      total += entry.uncompressedSize;
      if (!Number.isSafeInteger(total) || total > 4 * 1024 ** 3 || entries.length >= 20000) {
        throw new Error("Lo ZIP supera i limiti di estrazione (4 GiB o 20.000 voci).");
      }
      entries.push({entry, parts});
    }
    const root = childPath(target.slice(0, target.lastIndexOf("/")) || "/",
      file.name.slice(0, -4) || "Archivio");
    const folders = new Set([root]);
    const files = new Set();
    const planned = entries.map(({entry, parts}) => {
      let path = root;
      for (const part of entry.directory ? parts : parts.slice(0, -1)) {
        path = childPath(path, part);
        folders.add(path);
      }
      if (!entry.directory) {
        path = childPath(path, parts.at(-1));
        if (files.has(path)) throw new Error("Nome duplicato nello ZIP: " + path);
        files.add(path);
      }
      return {entry, path};
    });
    for (const path of folders) {
      if (files.has(path)) throw new Error("File e cartella hanno lo stesso nome nello ZIP: " + path);
    }
    for (const path of folders) await makeFolder(peer, path);
    let completed = 0;
    for (const {entry, path} of planned) {
      if (entry.directory) continue;
      await putFile(peer, path, sink => entry.getData(sink, {...zipOptions, checkSignature: true,
        checkOverlappingEntry: true}), entry.uncompressedSize, bytes => progress(completed + bytes, total));
      completed += entry.uncompressedSize;
    }
  } finally { await reader.close(); }
}

export async function uploadItems(peer, target, sources, askZip, progress, signal) {
  const summary = {uploaded: 0, skipped: 0, errors: []};
  let index = 0;
  for (const item of sources) {
    signal?.throwIfAborted();
    const path = (target === "/" ? "" : target) + item.path;
    progress(item.path, index, sources.length);
    const report = (bytes, total) => {
      progress(item.path, index + (total ? Math.min(bytes / total, .99) : 0), sources.length);
    };
    try {
      if (item.directory) {
        await makeFolder(peer, path);
        summary.uploaded++;
      } else {
        const mode = /\.zip$/i.test(item.file.name) ? await askZip(item.file.name) : "keep";
        if (mode === "skip") summary.skipped++;
        else {
          if (mode === "extract") await unpack(peer, path, item.file, report);
          else await putFile(peer, path, sink => item.file.stream().pipeTo(sink),
            item.file.size, bytes => report(bytes, item.file.size));
          summary.uploaded++;
        }
      }
    } catch (error) { summary.errors.push({path, error}); }
    index++;
    progress(item.path, index, sources.length);
  }
  return summary;
}

export function downloadURL(blob, name) {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}

async function* downloadTree(peer, path, name, info) {
  archiveParts(name);
  yield {path, name, info};
  if (info.kind !== "directory") return;
  for (const entry of await peer.call("list", {path})) {
    const child = childPath(path, entry.name);
    yield* downloadTree(peer, child, name + "/" + entry.name, entry);
  }
}

function downloadStream(peer, path, progress) {
  const chunks = peer.readChunks(path);
  let length = 0;
  return new ReadableStream({
    async pull(controller) {
      const {value, done} = await chunks.next();
      if (done) controller.close();
      else {
        length += value.length;
        progress(length);
        controller.enqueue(value);
      }
    },
    cancel: () => chunks.return(),
  });
}

export async function downloadItems(peer, directory, selection, progress) {
  const archive = selection.length !== 1 || selection[0].kind === "directory";
  const name = archive ? (selection.length === 1 ? selection[0].name : "pacfs-download") + ".zip" : selection[0].name;
  let destination;
  if (typeof showSaveFilePicker === "function") {
    try { destination = await showSaveFilePicker({suggestedName: name}); }
    catch (error) {
      if (error.name !== "SecurityError" && error.name !== "NotSupportedError") throw error;
    }
  }
  const stream = destination ? await destination.createWritable() : null;
  try {
    if (!archive) {
      const file = selection[0];
      const bytes = downloadStream(peer, childPath(directory, file.name), done => progress(name, done, file.size));
      if (stream) await bytes.pipeTo(stream);
      else downloadURL(await new Response(bytes).blob(), name);
      return;
    }
    progress("Lettura cartelle", 0, null);
    const entries = [];
    for (const item of selection) {
      for await (const entry of downloadTree(peer, childPath(directory, item.name), item.name, item)) {
        entries.push(entry);
      }
    }
    const {ZipWriter, BlobWriter} = await loadZip();
    const output = stream ? new WritableStream({
      write: bytes => stream.write(bytes),
      close: () => stream.close(),
    }) : new BlobWriter("application/zip");
    const writer = new ZipWriter(output, zipOptions);
    for (const [index, entry] of entries.entries()) {
      const {path, name, info} = entry;
      progress(name, index, entries.length);
      if (info.kind === "directory") await writer.add(name, null, {directory: true});
      else await writer.add(name, downloadStream(peer, path, bytes => {
        progress(name, index + (info.size ? Math.min(bytes / info.size, .99) : 0), entries.length);
      }), {level: 0});
      progress(name, index + 1, entries.length);
    }
    const result = await writer.close();
    if (!stream) downloadURL(result, name);
  } catch (error) {
    if (stream) await stream.abort().catch(() => {});
    throw error;
  }
}
