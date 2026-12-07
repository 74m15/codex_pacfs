export function moveWorker(port, notify) {
  const worker = new Worker(new URL("./fsmove-worker.mjs", import.meta.url), {type: "module"});
  const pending = new Map();
  const lifecycle = new AbortController();
  let nextId = 0;
  let failure;

  function fail(error) {
    if (failure) return;
    failure = error;
    lifecycle.abort();
    worker.terminate();
    for (const {reject} of pending.values()) reject(error);
    pending.clear();
  }

  worker.onmessage = ({data}) => {
    if (data.type) {
      notify(data);
      return;
    }
    const request = pending.get(data.id);
    if (!request) return;
    pending.delete(data.id);
    request.resolve(data);
  };
  worker.onerror = event => {
    fail(new Error(event.message || "Il worker FSmove si è fermato."));
    notify({type: "failure", error: failure.message});
  };
  worker.onmessageerror = () => {
    fail(new Error("Messaggio del worker FSmove non leggibile."));
    notify({type: "failure", error: failure.message});
  };

  function send(method, data) {
    if (!failure) worker.postMessage({method, ...data});
  }

  function request(method, data, transfer = []) {
    if (failure) return Promise.reject(failure);
    return new Promise((resolve, reject) => {
      const id = ++nextId;
      pending.set(id, {resolve, reject});
      try { worker.postMessage({id, method, ...data}, transfer); }
      catch (error) { pending.delete(id); reject(error); }
    });
  }

  const boundary = () => send("boundary", {wall: Date.now()});
  const options = {signal: lifecycle.signal};
  document.addEventListener("freeze", boundary, options);
  document.addEventListener("resume", boundary, options);
  for (const event of ["pagehide", "pageshow"]) {
    addEventListener(event, ({persisted}) => { if (persisted) boundary(); }, options);
  }

  return {ready: request("init", {port}, [port]), request, send,
    close() { fail(new Error("Connessione FSmove chiusa.")); }};
}
