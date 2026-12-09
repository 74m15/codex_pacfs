import {FsError} from "./rpc.mjs";

function parts(path) {
  if (typeof path !== "string" || !path.startsWith("/")) throw new FsError("ValueError", "Invalid path");
  const components = path.split("/").filter(Boolean);
  if (components.some(name => name === "." || name === ".." || /[\\\x00]/.test(name))) {
    throw new FsError("ValueError", "Invalid path component");
  }
  return components;
}

const nameOf = path => path.split("/").at(-1);
const parentOf = path => path.slice(0, path.lastIndexOf("/")) || "/";
const pathOf = path => "/" + parts(path).join("/");
const directory = name => ({name, kind: "directory", size: null, version: null});
const file = (name, size, version) => ({name, kind: "file", size, version});

function writablePath(path) {
  const key = pathOf(path);
  if (key === "/") throw new FsError("PermissionError", "Root is protected");
  return key;
}

function request(pending) {
  return new Promise((resolve, reject) => {
    pending.onsuccess = () => resolve(pending.result);
    pending.onerror = () => reject(pending.error);
  });
}

export class IndexedDBBackend {
  constructor(database) { this.database = database; }

  static async open(name, {scope = "public", tabId} = {}) {
    if (scope !== "public" && scope !== "private") throw new TypeError("Invalid scope");
    if (scope === "private" && !tabId) throw new TypeError("Private storage requires a tab ID");
    const dbName = "pacfs:" + JSON.stringify([scope, scope === "private" ? tabId : null, name]);
    const open = indexedDB.open(dbName, 1);
    open.onupgradeneeded = () => {
      open.result.createObjectStore("entries").put(directory(""), "/");
      open.result.createObjectStore("data");
    };
    const db = await request(open);
    db.onversionchange = () => db.close();
    return new IndexedDBBackend(db);
  }

  async #transaction(mode, work) {
    const tx = this.database.transaction(["entries", "data"], mode);
    const settled = new Promise((resolve, reject) => {
      tx.oncomplete = resolve;
      tx.onabort = () => reject(tx.error ?? new Error("IndexedDB transaction aborted"));
    });
    try {
      const result = await work(tx.objectStore("entries"), tx.objectStore("data"));
      await settled;
      return result;
    } catch (error) {
      try { tx.abort(); } catch { /* already closed */ }
      await settled.catch(() => {});
      throw error;
    }
  }

  async #entry(entries, key) {
    const entry = await request(entries.get(key));
    if (!entry) throw new FsError("FileNotFoundError", key);
    return entry;
  }

  async #directory(entries, key) {
    if ((await this.#entry(entries, key)).kind !== "directory") {
      throw new FsError("NotADirectoryError", key);
    }
  }

  stat(path) {
    return this.#transaction("readonly", entries => this.#entry(entries, pathOf(path)));
  }

  list(path) {
    const key = pathOf(path);
    return this.#transaction("readonly", async entries => {
      await this.#directory(entries, key);
      const keys = await request(entries.getAllKeys());
      return Promise.all(keys.filter(child => child !== key && parentOf(child) === key)
        .map(child => this.#entry(entries, child)));
    });
  }

  async read(path) {
    return new Uint8Array(await (await this.readBlob(path)).arrayBuffer());
  }

  async readBlob(path) {
    const key = pathOf(path);
    const payload = await this.#transaction("readonly", async (entries, data) => {
      if ((await this.#entry(entries, key)).kind === "directory") throw new FsError("IsADirectoryError", key);
      return request(data.get(key));
    });
    return payload instanceof Blob ? payload : new Blob([payload]);
  }

  write(path, bytes, options) {
    return this.writeBlob(path, new Blob([bytes]), options);
  }

  writeBlob(path, blob, {version, createOnly} = {}) {
    const key = writablePath(path);
    return this.#transaction("readwrite", async (entries, data) => {
      await this.#directory(entries, parentOf(key));
      const current = await request(entries.get(key));
      if (createOnly && current) throw new FsError("FileExistsError", key);
      if (version != null && version !== current?.version) throw new FsError("ConflictError", key);
      if (current?.kind === "directory") throw new FsError("IsADirectoryError", key);
      const entry = {...file(nameOf(key), blob.size, crypto.randomUUID()),
        created_at: current?.created_at ?? new Date().toISOString()};
      await request(entries.put(entry, key));
      await request(data.put(blob, key));
      return entry;
    });
  }

  mkdir(path) {
    const key = writablePath(path);
    return this.#transaction("readwrite", async entries => {
      await this.#directory(entries, parentOf(key));
      if (await request(entries.get(key))) throw new FsError("FileExistsError", key);
      const entry = {...directory(nameOf(key)), created_at: new Date().toISOString()};
      await request(entries.put(entry, key));
      return entry;
    });
  }

  setCreatedAt(path, timestamp) {
    if (typeof timestamp !== "string" || !Number.isFinite(Date.parse(timestamp))) return false;
    const key = writablePath(path);
    return this.#transaction("readwrite", async entries => {
      const entry = await this.#entry(entries, key);
      await request(entries.put({...entry, created_at: timestamp}, key));
      return true;
    });
  }

  remove(path) {
    const key = writablePath(path);
    return this.#transaction("readwrite", async (entries, data) => {
      await this.#entry(entries, key);
      const keys = await request(entries.getAllKeys());
      if (keys.some(child => child.startsWith(key + "/"))) throw new FsError("OSError", "Directory not empty");
      await request(entries.delete(key));
      await request(data.delete(key));
    });
  }

  rename(source, target) {
    const oldKey = writablePath(source);
    const newKey = writablePath(target);
    if (newKey.startsWith(oldKey + "/")) throw new FsError("ValueError", "Destination is inside source");
    return this.#transaction("readwrite", async (entries, data) => {
      await this.#entry(entries, oldKey);
      await this.#directory(entries, parentOf(newKey));
      if (await request(entries.get(newKey))) throw new FsError("FileExistsError", newKey);
      const keys = await request(entries.getAllKeys());
      for (const key of keys.filter(key => key === oldKey || key.startsWith(oldKey + "/"))) {
        const entry = await this.#entry(entries, key);
        const next = newKey + key.slice(oldKey.length);
        await request(entries.put({...entry, name: nameOf(next)}, next));
        if (entry.kind === "file") {
          await request(data.put(await request(data.get(key)), next));
          await request(data.delete(key));
        }
        await request(entries.delete(key));
      }
    });
  }
}

async function snapshot(handle) {
  const fresh = await handle.getFile();
  const bytes = new Uint8Array(await fresh.arrayBuffer());
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", bytes));
  const version = Array.from(digest, byte => byte.toString(16).padStart(2, "0")).join("");
  return {bytes, entry: file(handle.name, fresh.size, version)};
}

export class DirectoryHandleBackend {
  constructor(root) { this.root = root; }

  async #directory(segments) {
    let handle = this.root;
    for (const segment of segments) handle = await handle.getDirectoryHandle(segment);
    return handle;
  }

  async #parent(path) {
    const segments = parts(writablePath(path));
    const name = segments.pop();
    return [await this.#directory(segments), name];
  }

  async #find(parent, name) {
    try { return await parent.getFileHandle(name); } catch (error) {
      if (error.name === "TypeMismatchError") return parent.getDirectoryHandle(name);
      if (error.name === "NotFoundError") return null;
      throw error;
    }
  }

  async #entry(handle) {
    return handle.kind === "directory" ? directory(handle.name) : (await snapshot(handle)).entry;
  }

  async stat(path) {
    if (pathOf(path) === "/") return directory(this.root.name);
    const handle = await this.#find(...await this.#parent(path));
    if (!handle) throw new FsError("FileNotFoundError", path);
    return this.#entry(handle);
  }

  async list(path) {
    const handle = await this.#directory(parts(path));
    const entries = [];
    for await (const child of handle.values()) entries.push(await this.#entry(child));
    return entries;
  }

  async read(path) {
    return new Uint8Array(await (await this.readBlob(path)).arrayBuffer());
  }

  async readBlob(path) {
    if (pathOf(path) === "/") throw new FsError("IsADirectoryError", path);
    const handle = await this.#find(...await this.#parent(path));
    if (!handle) throw new FsError("FileNotFoundError", path);
    if (handle.kind === "directory") throw new FsError("IsADirectoryError", path);
    return handle.getFile();
  }

  async write(path, bytes, options) {
    return this.writeBlob(path, new Blob([bytes]), options);
  }

  async writeBlob(path, blob, {version, createOnly} = {}) {
    const [parent, name] = await this.#parent(path);
    const current = await this.#find(parent, name);
    if (createOnly && current) throw new FsError("FileExistsError", path);
    if (current?.kind === "directory") throw new FsError("IsADirectoryError", path);
    if (version != null && (!current || (await snapshot(current)).entry.version !== version)) {
      throw new FsError("ConflictError", path);
    }
    const handle = current ?? await parent.getFileHandle(name, {create: true});
    const stream = await handle.createWritable();
    try {
      await stream.write(blob);
      await stream.close();
    } catch (error) {
      await stream.abort().catch(() => {});
      throw error;
    }
    return this.#entry(handle);
  }

  async mkdir(path) {
    const [parent, name] = await this.#parent(path);
    if (await this.#find(parent, name)) throw new FsError("FileExistsError", path);
    return this.#entry(await parent.getDirectoryHandle(name, {create: true}));
  }

  async remove(path) {
    const [parent, name] = await this.#parent(path);
    await parent.removeEntry(name);
  }

  async rename() {
    throw new FsError("NotImplementedError", "Portable rename is unavailable for directory handles");
  }
}
