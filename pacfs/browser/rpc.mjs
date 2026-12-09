import {transferHandler} from "./transfers.mjs";

const methods = new Set(["stat", "list", "read", "write", "mkdir", "remove", "rename", "set_created_at"]);
const transferMethods = new Set(["open_read", "read_chunk", "open_write", "write_chunk", "finish_write", "close_transfer"]);
export const maxBytes = 16 * 1024 * 1024;

export class FsError extends Error {
  constructor(name, message) {
    super(message);
    this.name = name;
  }
}

export function encodeBytes(bytes) {
  if (bytes.length > maxBytes) throw new FsError("TransferLimitError", "File exceeds RPC message limit");
  let text = "";
  for (let offset = 0; offset < bytes.length; offset += 8192) {
    text += String.fromCharCode(...bytes.subarray(offset, offset + 8192));
  }
  return btoa(text);
}

export function decodeBytes(text) {
  if (typeof text !== "string" || text.length > Math.ceil(maxBytes / 3) * 4) {
    throw new FsError("TransferLimitError", "Invalid or oversized binary payload");
  }
  const bytes = Uint8Array.from(atob(text), char => char.charCodeAt(0));
  if (bytes.length > maxBytes) throw new FsError("TransferLimitError", "File exceeds RPC message limit");
  return bytes;
}

export function serveBackend(backend, exportId) {
  const transfer = transferHandler(backend, {decodeBytes, encodeBytes, FsError});
  return async payload => {
    const request = JSON.parse(payload);
    const response = {jsonrpc: "2.0", id: request?.id ?? null};
    try {
      const {method, params = {}} = request;
      if (request.jsonrpc !== "2.0" || typeof request.id !== "string" || !method?.startsWith("fs.")) {
        return JSON.stringify({...response, error: {code: -32600, message: "Invalid request"}});
      }
      const name = method.slice(3);
      if (!methods.has(name) && !transferMethods.has(name)) {
        return JSON.stringify({...response, error: {code: -32601, message: "Unknown method"}});
      }
      const route = params.route ?? [];
      if (!Array.isArray(route) || route.length >= 16 || route.includes(exportId) ||
          route.some(hop => typeof hop !== "string" || hop.length > 256)) {
        throw new FsError("MountError", "Invalid export route or cycle");
      }
      const {path, source, target, data_b64, version, create_only} = params;
      if (transferMethods.has(name)) {
        response.result = await transfer(name, params);
      } else if (name === "write") {
        response.result = await backend.write(path, decodeBytes(data_b64), {version, createOnly: create_only});
      } else if (name === "read") {
        const data = backend.readBlob ? await backend.readBlob(path) : await backend.read(path);
        if ((data.size ?? data.length) > maxBytes) {
          throw new FsError("TransferLimitError", "Use a chunked download for this file");
        }
        const bytes = data instanceof Blob ? new Uint8Array(await data.arrayBuffer()) : data;
        response.result = {data_b64: encodeBytes(bytes)};
      } else if (name === "rename") {
        await backend.rename(source, target);
      } else if (name === "set_created_at") {
        response.result = (await backend.setCreatedAt?.(path, params.created_at)) ?? false;
      } else {
        response.result = await backend[name](path);
      }
      response.result ??= null;
    } catch (error) {
      const kind = {"NotFoundError": "FileNotFoundError", "TypeMismatchError": "NotADirectoryError",
        "NotAllowedError": "PermissionError", "InvalidModificationError": "OSError"}[error.name] ??
        (error instanceof FsError ? error.name : "OSError");
      response.error = {code: -32000, message: "Filesystem operation failed", data: {kind}};
    }
    return JSON.stringify(response);
  };
}

export class Peer {
  #pending = new Map();
  #sequence = 0;
  #closed = false;

  constructor(channel) {
    this.channel = channel;
    channel.addEventListener("message", this.#receive);
    channel.addEventListener("close", this.close);
    channel.start?.();
  }

  #send(payload) {
    if (this.channel.postMessage) this.channel.postMessage(payload);
    else this.channel.send(payload);
  }

  #receive = async ({data}) => {
    if (typeof data !== "string") return;
    let message;
    try { message = JSON.parse(data); } catch { return; }
    if (message && typeof message === "object" && "method" in message && this.handler) {
      try { this.#send(await this.handler(data)); } catch {
        this.#send(JSON.stringify({jsonrpc: "2.0", id: message.id,
          error: {code: -32603, message: "RPC dispatch failed"}}));
      }
    } else {
      this.#pending.get(message?.id)?.resolve(message);
    }
  };

  close = () => {
    this.#closed = true;
    this.channel.removeEventListener("message", this.#receive);
    this.channel.removeEventListener("close", this.close);
    for (const call of this.#pending.values()) call.reject(new Error("RPC peer closed"));
    this.#pending.clear();
  };

  async exchangeJSON(payload) {
    if (this.#closed) throw new Error("RPC peer closed");
    const request = JSON.parse(payload);
    const originalId = request.id;
    request.id = String(++this.#sequence);
    const id = request.id;
    let timer;
    try {
      const response = await new Promise((resolve, reject) => {
        this.#pending.set(id, {resolve, reject});
        timer = setTimeout(() => reject(new Error("RPC request timed out")), 60000);
        this.#send(JSON.stringify(request));
      });
      return JSON.stringify({...response, id: originalId});
    } finally {
      clearTimeout(timer);
      this.#pending.delete(id);
    }
  }

  async call(method, params) {
    const message = JSON.parse(await this.exchangeJSON(JSON.stringify({
      jsonrpc: "2.0", id: "client", method: "fs." + method, params,
    })));
    if (message.error) throw new FsError(message.error.data?.kind ?? "RPCError", message.error.message);
    return message.result;
  }
  async *readChunks(path, {entry_ids, export_mime_type} = {}) {
    const {transfer_id} = await this.call("open_read", {path, entry_ids, export_mime_type});
    let offset = 0;
    try {
      while (true) {
        const result = await this.call("read_chunk", {transfer_id, offset});
        if (result.eof) break;
        const bytes = decodeBytes(result.data_b64);
        if (!bytes.length) throw new FsError("OSError", "Empty download chunk");
        offset += bytes.length;
        yield bytes;
      }
    } finally {
      await this.call("close_transfer", {transfer_id}).catch(() => {});
    }
  }

  async readFile(path) {
    try {
      return decodeBytes((await this.call("read", {path})).data_b64);
    } catch (error) {
      if (error.name !== "TransferLimitError") throw error;
    }
    const parts = [];
    for await (const chunk of this.readChunks(path)) parts.push(chunk);
    return new Uint8Array(await new Blob(parts).arrayBuffer());
  }

  async writeFile(path, data, options = {}) {
    const blob = data instanceof Blob ? data : new Blob([data]);
    if (blob.size <= maxBytes) {
      try {
        return await this.call("write", {...options, path,
          data_b64: encodeBytes(new Uint8Array(await blob.arrayBuffer()))});
      } catch (error) {
        if (error.name !== "TransferLimitError") throw error;
      }
    }
    const {transfer_id, chunk_size} = await this.call("open_write", {path,
      version: options.version, create_only: options.create_only});
    try {
      for (let offset = 0; offset < blob.size; offset += chunk_size) {
        const chunk = new Uint8Array(await blob.slice(offset, offset + chunk_size).arrayBuffer());
        await this.call("write_chunk", {transfer_id, offset, data_b64: encodeBytes(chunk)});
      }
      return await this.call("finish_write", {transfer_id, size: blob.size});
    } catch (error) {
      await this.call("close_transfer", {transfer_id}).catch(() => {});
      throw error;
    }
  }

}

export async function connectRelay(url, role, token, handler) {
  const socket = new WebSocket(url);
  try {
    await new Promise((resolve, reject) => {
      socket.addEventListener("open", resolve, {once: true});
      socket.addEventListener("error", reject, {once: true});
    });
    const peer = new Peer(socket);
    peer.handler = handler;
    await new Promise((resolve, reject) => {
      socket.addEventListener("message", event => {
        try {
          if (JSON.parse(event.data).ready !== true) throw new Error("Invalid relay response");
          resolve();
        } catch (error) { reject(error); }
      }, {once: true});
      socket.addEventListener("close", () => reject(new Error("Relay authentication failed")), {once: true});
      socket.send(JSON.stringify({role, token}));
    });
    return {peer, close: () => socket.close()};
  } catch (error) {
    socket.close();
    throw error;
  }
}
