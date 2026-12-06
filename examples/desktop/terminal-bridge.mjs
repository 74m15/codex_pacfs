import {Peer} from "../../../pacfs/browser/rpc.mjs";

const embedded = self !== parent && new URLSearchParams(location.search).has("pacfs");
let authPeer;
let requestId;

export function reportDesktopProjection(mode) {
  if (embedded && requestId) {
    parent.postMessage({type: "pacfs:terminal-projection", requestId, mode}, location.origin);
  }
}

export function disconnectDesktop() {
  if (!embedded || !requestId) return;
  parent.postMessage({type: "pacfs:terminal-disconnect", requestId}, location.origin);
  authPeer?.close();
  authPeer?.channel.close();
  authPeer = null;
  requestId = null;
}

export function connectDesktop() {
  if (!embedded) return Promise.resolve(null);
  const nonce = crypto.randomUUID();
  requestId = nonce;
  return new Promise((resolve, reject) => {
    const listener = ({source, origin, data}) => {
      if (source !== parent || origin !== location.origin ||
          data?.type !== "pacfs:terminal-ready" || data.requestId !== nonce) return;
      cleanup();
      if (requestId !== nonce || data.error) {
        data.port?.close();
        data.directPort?.close();
        data.authPort?.close();
        reject(new Error(data.error ?? "Terminal connection replaced"));
        return;
      }
      authPeer = new Peer(data.authPort);
      resolve({port: data.port, directPort: data.directPort,
        wheelURL: data.wheelURL, pyodideURL: data.pyodideURL});
    };
    const cleanup = () => {
      clearTimeout(timer);
      removeEventListener("message", listener);
    };
    const timer = setTimeout(() => {
      cleanup();
      reject(new Error("VFS connection timed out"));
    }, 75000);
    addEventListener("message", listener);
    parent.postMessage({type: "pacfs:terminal-connect", requestId: nonce}, location.origin);
  });
}

export function desktopSSO(original) {
  if (!embedded) return original;
  return Object.fromEntries(Object.keys(original).map(method => [method, async args => {
    if (!authPeer) throw new Error("Desktop SSO is unavailable");
    const result = JSON.parse(await authPeer.exchangeJSON(JSON.stringify({
      jsonrpc: "2.0", id: "sso", method, params: args,
    })));
    if (result.error) {
      throw Object.assign(new Error(result.error.message), {code: result.error.data?.code});
    }
    return result.result;
  }]));
}
