import assert from "node:assert/strict";
import test from "node:test";

import {decodeBytes, encodeBytes, FsError} from "../pacfs/browser/rpc.mjs";
import {FSmove, moveDirectory} from "../examples/desktop/fsmove.mjs";
import {MoveClock} from "../examples/desktop/fsmove-clock.mjs";

const encode = value => new TextEncoder().encode(value);
const decode = value => new TextDecoder().decode(value);

function fixture() {
  const entries = new Map();
  const staged = new Map();
  const commits = [];
  let version = 0;
  const entry = path => {
    const item = entries.get(path);
    if (!item) throw new FsError("FileNotFoundError", path);
    return item;
  };
  const save = (path, data) => entries.set(path, {kind: "file", size: data.length, version: String(version++), data});
  const directory = path => entries.set(path, {kind: "directory", size: null, version: null});
  for (const path of ["/work", "/work/source", "/documenti", "/documenti/dest"]) directory(path);
  const peer = {
    async readFile(path) { return entry(path).data; },
    async writeFile(path, data, {create_only} = {}) {
      if (create_only && entries.has(path)) throw new FsError("FileExistsError", path);
      save(path, data);
    },
    async *readChunks(path) {
      const data = entry(path).data;
      for (let offset = 0; offset < data.length; offset += 400_000) yield data.slice(offset, offset + 400_000);
    },
    async call(method, params) {
      const {path, transfer_id} = params;
      switch (method) {
        case "stat": return entry(path);
        case "list": {
          entry(path);
          return [...entries].filter(([key]) => key.slice(0, key.lastIndexOf("/")) === path)
            .map(([key, item]) => ({...item, name: key.split("/").at(-1)}));
        }
        case "list_many": return Promise.all(params.folders.map(folder => peer.call("list", folder)));
        case "mkdir":
          if (entries.has(path)) throw new FsError("FileExistsError", path);
          directory(path);
          return;
        case "remove":
          entry(path);
          entries.delete(path);
          return;
        case "open_write":
          staged.set(transfer_id, {...params, parts: [], size: 0});
          return {chunk_size: 128 * 1024};
        case "write_chunk": {
          const transfer = staged.get(transfer_id);
          const data = decodeBytes(params.data_b64);
          assert.equal(params.offset, transfer.size);
          transfer.parts.push(data);
          transfer.size += data.length;
          peer.onWrite?.(transfer);
          return {offset: transfer.size};
        }
        case "finish_write": {
          const transfer = staged.get(transfer_id);
          const existing = entries.get(transfer.path);
          assert.equal(params.size, transfer.size);
          if (transfer.create_only && existing) throw new FsError("FileExistsError", transfer.path);
          if (transfer.version != null && existing?.version !== transfer.version) {
            throw new FsError("ConflictError", transfer.path);
          }
          save(transfer.path, new Uint8Array(await new Blob(transfer.parts).arrayBuffer()));
          commits.push(transfer.path);
          peer.onCommit?.(transfer.path);
          return;
        }
        case "close_transfer":
          staged.delete(transfer_id);
          return;
        default: throw new Error("Unexpected RPC " + method);
      }
    },
  };
  return {peer, entries, staged, commits, directory, file: (path, data) => save(path, encode(data)),
    newCopy: () => new FSmove(peer, {report() {}, canOverwrite: () => true})};
}

const source = "/work/source";
const destination = "/documenti/dest";
const checkpoint = moveDirectory + "/.pacfs-copy.json";
const signal = () => new AbortController().signal;
const unexpectedConflict = () => assert.fail("Unexpected conflict");

function archivedLog(f, log) {
  const path = moveDirectory + "/log-fsmove-" + log.id + ".json";
  assert.deepEqual([...f.entries.keys()].filter(name => name.startsWith(moveDirectory + "/")), [path]);
  assert.deepEqual(JSON.parse(decode(f.entries.get(path).data)), log);
}

test("inventory reports running totals while reading up to fifteen folders per batch", async () => {
  const f = fixture();
  const folders = Array.from({length: 18}, (_, index) => "folder-" + index);
  for (const name of folders) {
    f.directory(source + "/" + name);
    f.file(source + "/" + name + "/data", "abc");
  }
  const batches = [];
  const call = f.peer.call;
  f.peer.call = (method, params) => {
    if (method === "list_many") batches.push(params.folders.length);
    return call(method, params);
  };
  const counters = [];
  const copy = new FSmove(f.peer, {report(update) {
    if (update.phase === "scan") counters.push(update.counts);
  }});
  await copy.run(signal(), unexpectedConflict, {source, destination});
  assert.deepEqual(batches, [15, 3]);
  assert.deepEqual(counters, [
    {dirs: 0, files: 0, bytes: 0, unknown: 0},
    {dirs: 18, files: 0, bytes: 0, unknown: 0},
    {dirs: 18, files: 15, bytes: 45, unknown: 0},
    {dirs: 18, files: 18, bytes: 54, unknown: 0},
  ]);
  assert.deepEqual(f.commits, folders.map(name => destination + "/" + name + "/data"));
});

test("resuming an interrupted inventory lists only folders without a saved batch", async () => {
  const f = fixture();
  for (let index = 0; index < 17; index++) {
    f.directory(source + "/folder-" + index);
    f.file(source + "/folder-" + index + "/data", String(index));
  }
  const batchHistory = [];
  const call = f.peer.call;
  f.peer.call = (method, params) => {
    if (method === "list_many") {
      batchHistory.push(params.folders.map(folder => folder.path));
      if (batchHistory.length === 2) throw new Error("Worker interrupted during the last batch");
    }
    return call(method, params);
  };
  const copy = f.newCopy();
  await assert.rejects(copy.run(signal(), unexpectedConflict, {source, destination}), /Worker interrupted/);
  assert.equal(f.commits.length, 0);

  const resumed = f.newCopy();
  const job = await resumed.load();
  assert.equal(job.scanParts, 2);
  assert.equal(job.total.files, 15);
  const result = await resumed.run(signal(), unexpectedConflict);
  assert.equal(result.done.files, 17);
  assert.deepEqual(batchHistory.map(batch => batch.length), [15, 2, 2]);
  assert.deepEqual(batchHistory[1], batchHistory[2]);
  archivedLog(f, result.log);
});

test("the active clock excludes suspended intervals and resumes measuring the current phase", () => {
  let time = 0;
  let wall = 0;
  const clock = new MoveClock({now: () => time, wall: () => wall});
  const advance = (active, elapsed = active) => { time += active; wall += elapsed; };
  clock.start("scan");
  advance(900);
  assert.deepEqual(clock.elapsed(), {scan: 900, copy: 0, uncertain: 0});
  advance(20 * 60_000);
  assert.deepEqual(clock.elapsed(), {scan: 900, copy: 0, uncertain: 1});
  advance(300);
  clock.start("copy");
  advance(0, 20 * 60_000);
  advance(600, 0);
  assert.deepEqual(clock.elapsed(), {scan: 1200, copy: 0, uncertain: 2});
  advance(500);
  clock.stop();
  advance(20_000);
  assert.deepEqual(clock.elapsed(), {scan: 1200, copy: 500, uncertain: 2});
});

test("timers retain preparation and active copy time across pause and resume", async t => {
  let time = 0;
  t.mock.method(performance, "now", () => time);
  const f = fixture();
  f.file(source + "/data", "abc");
  const call = f.peer.call;
  f.peer.call = (method, params) => {
    if (method === "list") time += 250;
    return call(method, params);
  };
  const controller = new AbortController();
  f.peer.onWrite = () => {
    time += 500;
    controller.abort();
  };
  const copy = f.newCopy();
  await assert.rejects(copy.run(controller.signal, unexpectedConflict, {source, destination}), {name: "AbortError"});
  assert.deepEqual(copy.elapsed(), {scan: 250, copy: 500, uncertain: 0});

  time += 10_000;
  const resumed = f.newCopy();
  await resumed.load();
  assert.deepEqual(resumed.elapsed(), {scan: 250, copy: 500, uncertain: 0});
  f.peer.onWrite = () => { time += 350; };
  const result = await resumed.run(signal(), unexpectedConflict);
  assert.deepEqual(result.timing, {scan: 250, copy: 850, uncertain: 0});
  assert.deepEqual(resumed.elapsed(), result.timing);
});

test("time spent waiting for a conflict decision is excluded", async t => {
  let time = 0;
  t.mock.method(performance, "now", () => time);
  const f = fixture();
  f.file(source + "/data", "new");
  f.file(destination + "/data", "old");
  const result = await f.newCopy().run(signal(), () => {
    time += 60_000;
    return "skip";
  }, {source, destination});
  assert.deepEqual(result.timing, {scan: 0, copy: 0, uncertain: 0});
});

test("copy merges folders and offers safe choices for file and folder name conflicts", async () => {
  const f = fixture();
  f.directory(source + "/sub");
  f.directory(source + "/sub/empty");
  f.directory(source + "/shared");
  f.directory(destination + "/shared");
  f.file(source + "/shared/added", "addition");
  f.file(destination + "/shared/kept", "keep");
  f.file(source + "/replace", "new");
  f.file(source + "/skip", "new");
  f.file(source + "/sub/data", "content");
  f.file(destination + "/sub", "existing file");
  f.file(destination + "/replace", "old");
  f.file(destination + "/skip", "keep");
  const copy = f.newCopy();
  await copy.create(source, destination);
  const choices = {sub: "rename", replace: "overwrite", skip: "skip"};
  const result = await copy.run(signal(), ({target, overwrite}) => {
    const name = target.split("/").at(-1);
    assert.equal(overwrite, name !== "sub");
    return choices[name];
  });
  assert.equal(result.done.dirs, 3);
  assert.equal(result.done.files, 3);
  assert.equal(result.skipped.files, 1);
  assert.equal(decode(f.entries.get(destination + "/sub (1)/data").data), "content");
  assert.equal(f.entries.get(destination + "/sub (1)/empty").kind, "directory");
  assert.equal(decode(f.entries.get(destination + "/sub").data), "existing file");
  assert.equal(decode(f.entries.get(destination + "/replace").data), "new");
  assert.equal(decode(f.entries.get(destination + "/skip").data), "keep");
  assert.equal(decode(f.entries.get(destination + "/shared/added").data), "addition");
  assert.equal(decode(f.entries.get(destination + "/shared/kept").data), "keep");
  archivedLog(f, result.log);
});

test("Google Apps receive Office names and conversion failures are recorded without stopping the copy", async () => {
  const f = fixture();
  f.file(source + "/Plan.docx", "existing in source");
  for (const [name, kind] of [["Plan", "document"], ["Budget", "spreadsheet"], ["Slides.pptx", "presentation"],
    ["Broken", "document"], ["Form", "form"]]) {
    f.file(source + "/" + name, "native");
    f.entries.get(source + "/" + name).mime_type = "application/vnd.google-apps." + kind;
  }
  const read = f.peer.readChunks;
  const expectedMimes = new Map([
    ["Plan", "wordprocessingml.document"], ["Budget", "spreadsheetml.sheet"],
    ["Slides.pptx", "presentationml.presentation"], ["Broken", "wordprocessingml.document"],
  ]);
  f.peer.readChunks = async function* (path, options) {
    const name = path.split("/").at(-1);
    if (!expectedMimes.has(name)) {
      assert.equal(options.export_mime_type, undefined);
      yield* read(path);
      return;
    }
    assert.equal(options.export_mime_type,
      "application/vnd.openxmlformats-officedocument." + expectedMimes.get(name));
    if (name === "Broken") throw new FsError("DriveExportError", "HTTP 403 (exportSizeLimitExceeded)");
    yield encode(name + " converted");
  };
  const result = await f.newCopy().run(signal(), unexpectedConflict, {source, destination});
  for (const [name, data] of [["Plan.docx", "existing in source"], ["Plan (1).docx", "Plan converted"],
    ["Budget.xlsx", "Budget converted"], ["Slides.pptx", "Slides.pptx converted"]]) {
    assert.equal(decode(f.entries.get(destination + "/" + name).data), data);
  }
  assert.equal(result.done.files, 4);
  assert.equal(result.skipped.files, 2);
  assert.equal(result.done.unknown, 0);
  assert.equal(result.log.convertGoogleApps, true);
  assert.equal(result.log.outcome, "completata");
  assert.deepEqual(result.log.exportErrors.map(({source, target, message}) => [source, target, message]).sort(), [
    [source + "/Broken", destination + "/Broken.docx", "HTTP 403 (exportSizeLimitExceeded)"],
    [source + "/Form", destination + "/Form", "Nessun formato di esportazione MS Office disponibile."],
  ]);
  assert.equal(f.staged.size, 0);
  archivedLog(f, result.log);
});

test("a legacy copy resumes with conversion enabled and obtains missing MIME from stat", async () => {
  const f = fixture();
  f.file(source + "/Done", "already copied");
  f.file(destination + "/Done", "already copied");
  f.file(source + "/Report", "native");
  f.entries.get(source + "/Report").mime_type = "application/vnd.google-apps.document";
  f.entries.get(source + "/Report").created_at = "2017-02-03T08:09:10Z";
  const copy = f.newCopy();
  await copy.create(source, destination);
  const job = copy.job;
  const inventory = [{relative: "/Done", kind: "file", size: 14, version: null},
    {relative: "/Report", kind: "file", size: null, version: null}];
  await f.peer.writeFile(moveDirectory + "/.pacfs-inventory-" + job.id + ".json", encode(JSON.stringify(inventory)));
  job.phase = "copy";
  job.total = {dirs: 0, files: 2, bytes: 14, unknown: 1};
  job.done = {dirs: 0, files: 1, bytes: 14, unknown: 0};
  job.next = 1;
  delete job.convertGoogleApps;
  await f.peer.writeFile(checkpoint, encode(JSON.stringify(job)));
  f.peer.readChunks = async function* (path, options) {
    assert.equal(path, source + "/Report");
    assert.ok(options.export_mime_type.endsWith("wordprocessingml.document"));
    yield encode("office");
  };
  const call = f.peer.call;
  const creationRequests = [];
  f.peer.call = (method, params) => {
    if (method === "set_created_at") return creationRequests.push(params);
    return call(method, params);
  };
  const result = await f.newCopy().run(signal(), unexpectedConflict);
  assert.deepEqual(f.commits, [destination + "/Report.docx"]);
  assert.equal(result.done.bytes, 20);
  assert.equal(result.log.convertGoogleApps, true);
  assert.deepEqual(creationRequests, [{path: destination + "/Report.docx", created_at: undefined}]);
});

test("copy keeps creation dates on exported files and new folders", async () => {
  const f = fixture();
  const original = "2017-02-03T08:09:10Z";
  f.directory(source + "/new");
  f.directory(source + "/existing");
  f.directory(destination + "/existing");
  f.file(source + "/new/Report", "sample");
  for (const path of ["/new", "/existing", "/new/Report"]) f.entries.get(source + path).created_at = original;
  f.entries.get(source + "/new/Report").mime_type = "application/vnd.google-apps.document";
  const call = f.peer.call;
  f.peer.call = (method, params) => {
    if (method === "set_created_at") {
      f.entries.get(params.path).created_at = params.created_at;
      return true;
    }
    return call(method, params);
  };
  await f.newCopy().run(signal(), unexpectedConflict, {source, destination});
  assert.equal(f.entries.get(destination + "/new").created_at, original);
  assert.equal(f.entries.get(destination + "/new/Report.docx").created_at, original);
  assert.equal(f.entries.get(destination + "/existing").created_at, undefined);
});

test("OneDrive targets use compatible names for exports and nested folders without merging source collisions", async () => {
  const f = fixture();
  const title = "Noleggio Sociale: Il Confronto tra Alice e Bob";
  f.file(source + "/" + title, "native");
  f.entries.get(source + "/" + title).mime_type = "application/vnd.google-apps.document";
  f.directory(source + "/Progetti:2026");
  f.file(source + "/Progetti:2026/a%2Fb%5Cc.txt", "first");
  f.directory(source + "/progetti_2026");
  f.file(source + "/progetti_2026/note.txt", "second");
  const read = f.peer.readChunks;
  f.peer.readChunks = async function* (path, options) {
    if (path === source + "/" + title) {
      assert.ok(options.export_mime_type.endsWith("wordprocessingml.document"));
      yield encode("office");
    } else {
      yield* read(path);
    }
  };
  const copy = new FSmove(f.peer, {report() {}, isOneDrive: path => path.startsWith(destination + "/")});
  await copy.run(signal(), unexpectedConflict, {source, destination});
  for (const [name, content] of [["Noleggio Sociale_ Il Confronto tra Alice e Bob.docx", "office"],
    ["Progetti_2026/a_b_c.txt", "first"], ["progetti_2026 (1)/note.txt", "second"]]) {
    assert.equal(decode(f.entries.get(destination + "/" + name).data), content);
  }
});

test("a failed OneDrive upload resumes from a legacy checkpoint with a compatible file name", async () => {
  const f = fixture();
  const raw = "Noleggio Sociale: Il Confronto";
  const oldTarget = destination + "/" + raw + ".docx";
  f.file(source + "/" + raw, "native");
  const mimeType = "application/vnd.google-apps.document";
  f.entries.get(source + "/" + raw).mime_type = mimeType;
  f.file(destination + "/Done", "already copied");
  const first = f.newCopy();
  await first.create(source, destination);
  const job = first.job;
  const inventory = [{relative: "/Done", kind: "file", size: 14, version: null},
    {relative: "/" + raw + ".docx", sourceRelative: "/" + raw, kind: "file", size: null, version: null, mimeType}];
  await f.peer.writeFile(moveDirectory + "/.pacfs-inventory-" + job.id + ".json", encode(JSON.stringify(inventory)));
  await f.peer.writeFile(checkpoint, encode(JSON.stringify({...job, phase: "copy", next: 1,
    total: {dirs: 0, files: 2, bytes: 14, unknown: 1}, done: {dirs: 0, files: 1, bytes: 14, unknown: 0},
    pending: {target: oldTarget, size: 6, fingerprint: "old-failed-upload"},
  })));
  const call = f.peer.call;
  f.peer.call = (method, params) => {
    assert.notEqual(params.path, oldTarget);
    return call(method, params);
  };
  f.peer.readChunks = async function* (path, options) {
    assert.equal(path, source + "/" + raw);
    assert.ok(options.export_mime_type.endsWith("wordprocessingml.document"));
    yield encode("office");
  };
  const resumed = new FSmove(f.peer, {report() {}, isOneDrive: path => path.startsWith(destination + "/")});
  const result = await resumed.run(signal(), unexpectedConflict);
  assert.deepEqual(f.commits, [destination + "/Noleggio Sociale_ Il Confronto.docx"]);
  assert.equal(result.done.files, 2);
});

test("disabling conversion is saved explicitly and skips native files when resumed", async () => {
  const f = fixture();
  f.file(source + "/Report", "native");
  f.entries.get(source + "/Report").mime_type = "application/vnd.google-apps.document";
  f.file(source + "/plain.pdf", "plain");
  const copy = f.newCopy();
  await copy.create(source, destination, false);
  assert.equal(JSON.parse(decode(await f.peer.readFile(checkpoint))).convertGoogleApps, false);
  const read = f.peer.readChunks;
  f.peer.readChunks = async function* (path, options) {
    assert.equal(path, source + "/plain.pdf");
    assert.equal(options.export_mime_type, undefined);
    yield* read(path);
  };
  const result = await f.newCopy().run(signal(), unexpectedConflict, {source, destination, convertGoogleApps: true});
  assert.deepEqual(f.commits, [destination + "/plain.pdf"]);
  assert.equal(result.skipped.files, 1);
  assert.equal(result.log.convertGoogleApps, false);
  assert.deepEqual(result.log.exportErrors, []);
});

test("duplicate source names are numbered without mixing their files or requesting a decision", async () => {
  const f = fixture();
  const call = f.peer.call;
  const file = (name, entry_id) => ({name, kind: "file", size: 3, version: null, entry_id});
  const dir = (name, entry_id) => ({name, kind: "directory", entry_id});
  const root = [file("foto.jpg", "foto-a"), file("foto.jpg", "foto-b"), file("foto (1).jpg"),
    file("foto.jpg", "foto-c"), file("foto.jpg", "foto-d"), dir("Album", "album-a"), dir("Album", "album-b")];
  const identities = new Map([
    ["foto-a", "one"], ["foto-b", "two"], ["foto-c", "tri"], ["foto-d", "qua"],
    ["album-a/doc-a", "red"], ["album-b/doc-b", "blu"],
  ]);
  f.file(source + "/foto (1).jpg", "old");
  f.peer.call = (method, args) => {
    if (method === "list" && args.path === source) return root;
    if (method === "list" && args.path === source + "/Album") {
      assert.equal(args.entry_ids.length, 1);
      return [file("doc", args.entry_ids[0] === "album-a" ? "doc-a" : "doc-b")];
    }
    if (method === "stat" && args.entry_ids) {
      assert.ok(identities.has(args.entry_ids.join("/")));
      return file("data");
    }
    return call(method, args);
  };
  const readChunks = f.peer.readChunks;
  f.peer.readChunks = async function* (path, {entry_ids} = {}) {
    if (entry_ids) {
      const content = identities.get(entry_ids.join("/"));
      assert.ok(content, path);
      yield encode(content);
    } else {
      yield* readChunks(path);
    }
  };

  const first = f.newCopy();
  await first.create(source, destination);
  const controller = new AbortController();
  f.peer.onWrite = transfer => {
    if (transfer.path.endsWith("foto (2).jpg")) controller.abort();
  };
  await assert.rejects(first.run(controller.signal, unexpectedConflict), {name: "AbortError"});
  const copy = f.newCopy();
  await copy.load();
  delete f.peer.onWrite;
  const result = await copy.run(signal(), unexpectedConflict);
  assert.equal(result.done.files, 7);
  assert.equal(result.done.dirs, 2);
  for (const [path, content] of [["foto.jpg", "one"], ["foto (1).jpg", "old"], ["foto (2).jpg", "two"],
    ["foto (3).jpg", "tri"], ["foto (4).jpg", "qua"], ["Album/doc", "red"], ["Album (1)/doc", "blu"]]) {
    assert.equal(decode(f.entries.get(destination + "/" + path).data), content);
  }
});

test("pause discards staged blocks and a new instance resumes at the saved file", async () => {
  const f = fixture();
  f.file(source + "/first", "done");
  f.file(source + "/second", "a".repeat(1_100_000));
  const copy = f.newCopy();
  await copy.create(source, destination);
  const controller = new AbortController();
  f.peer.onWrite = transfer => {
    if (transfer.path.endsWith("/second")) controller.abort();
  };
  await assert.rejects(copy.run(controller.signal, unexpectedConflict), {name: "AbortError"});
  assert.equal(f.staged.size, 0);
  assert.equal(f.entries.has(destination + "/second"), false);

  const resumed = f.newCopy();
  assert.equal((await resumed.load()).next, 1);
  delete f.peer.onWrite;
  const result = await resumed.run(signal(), unexpectedConflict);
  assert.equal(result.done.files, 2);
  assert.equal(f.entries.get(destination + "/second").size, 1_100_000);
  assert.deepEqual(f.commits, [destination + "/first", destination + "/second"]);
});

test("a lost commit reply is reconciled from the persisted fingerprint", async () => {
  const f = fixture();
  f.file(source + "/file", "content");
  const copy = f.newCopy();
  await copy.create(source, destination);
  f.peer.onCommit = () => { throw new Error("Lost response"); };
  await assert.rejects(copy.run(signal(), unexpectedConflict), /Lost response/);
  const resumed = f.newCopy();
  assert.equal((await resumed.load()).files[0].pending.target, destination + "/file");
  const result = await resumed.run(signal(), unexpectedConflict);
  assert.equal(result.done.files, 1);
  assert.deepEqual(f.commits, [destination + "/file"]);
});

test("the user can skip individual metadata and write errors and keep copying", async () => {
  const f = fixture();
  for (const name of ["bad-listing", "bad-write", "good"]) f.file(source + "/" + name, name);
  const call = f.peer.call;
  f.peer.call = (method, params) => {
    if (method === "stat" && params.path === destination + "/bad-listing") {
      throw new FsError("DriveResponseError", "Invalid item list (HTTP 200)");
    }
    if (method === "finish_write" && f.staged.get(params.transfer_id).path === destination + "/bad-write") {
      throw new FsError("OSError", "Write failed");
    }
    return call(method, params);
  };
  const prompts = [];
  const copy = new FSmove(f.peer, {report() {}, async resolveError({problem}) {
    assert.equal(f.staged.size, 0);
    prompts.push(problem);
    return "skip";
  }});
  const result = await copy.run(signal(), unexpectedConflict, {source, destination});
  assert.equal(result.done.files, 1);
  assert.equal(result.skipped.files, 2);
  assert.deepEqual(prompts.map(({operation, target, error}) => [operation, target, error]), [
    ["destination_metadata", destination + "/bad-listing", "DriveResponseError"],
    ["write", destination + "/bad-write", "OSError"],
  ]);
  assert.deepEqual(result.log.copyErrors, prompts);
  assert.deepEqual(f.commits, [destination + "/good"]);
  archivedLog(f, result.log);
});

test("suspending on an error leaves the file eligible for resume", async () => {
  const f = fixture();
  f.file(source + "/retry", "retry");
  const call = f.peer.call;
  let fails = true;
  f.peer.call = (method, params) => {
    if (fails && method === "stat" && params.path === destination + "/retry") {
      throw new FsError("OSError", "Destination check failed");
    }
    return call(method, params);
  };
  const controller = new AbortController();
  const copy = new FSmove(f.peer, {report() {}, resolveError() { controller.abort(); }});
  await assert.rejects(copy.run(controller.signal, unexpectedConflict, {source, destination}), {name: "AbortError"});
  assert.equal(copy.job.next, 0);
  fails = false;
  const result = await f.newCopy().run(signal(), unexpectedConflict);
  assert.equal(result.done.files, 1);
  assert.deepEqual(result.log.copyErrors, []);
});

test("a failed checkpoint write stops the job before the file is committed", async () => {
  const f = fixture();
  f.file(source + "/data", "data");
  const write = f.peer.writeFile;
  f.peer.writeFile = (path, data, options) => {
    if (path === checkpoint && JSON.parse(decode(data)).files?.[0]?.pending) {
      throw new FsError("OSError", "Checkpoint storage unavailable");
    }
    return write(path, data, options);
  };
  const copy = new FSmove(f.peer, {report() {}, resolveError: () => assert.fail("Cannot save the skip")});
  await assert.rejects(copy.run(signal(), unexpectedConflict, {source, destination}), /Checkpoint storage unavailable/);
  assert.equal(f.staged.size, 0);
  assert.deepEqual(f.commits, []);
});

test("the queue refills past a slow first file and resumes without repeating confirmed files", {timeout: 3000}, async () => {
  const f = fixture();
  const names = ["first", "second", "third", "fourth", "fifth", "sixth"];
  for (const name of names) f.file(source + "/" + name, name);
  const stages = new Map();
  const directCommits = [];
  let maxParallel = 0;
  let lostResponse = true;
  const {promise, resolve} = Promise.withResolvers();
  const call = f.peer.call;
  const write = f.peer.writeFile;
  f.peer.writeFile = async (path, data, options) => {
    await write(path, data, options);
    if (path === checkpoint) {
      const {completed} = JSON.parse(decode(data));
      if (completed?.[0]?.[0] === 1 && completed[0][1] === names.length) resolve();
    }
  };
  f.peer.call = async (method, params) => {
    if (method === "copy_limit") return 3;
    if (method === "copy_list") return call("list_many", params);
    if (method === "copy_stat") return call("stat", params);
    if (method === "copy_end") return assert.equal(stages.size, 0);
    if (!method.startsWith("copy_")) return call(method, params);
    const {transfer_id, target} = params;
    switch (method) {
      case "copy_start": {
        assert.equal(params.batch_contents, true);
        const data = f.entries.get(params.source).data;
        const stage = {state: "preparing", bytes: data.length, uploaded: 0, data};
        stages.set(transfer_id, stage);
        maxParallel = Math.max(maxParallel, stages.size);
        const block = await crypto.subtle.digest("SHA-256", data);
        const fingerprint = encodeBytes(new Uint8Array(await crypto.subtle.digest("SHA-256", block)));
        Object.assign(stage, {state: "ready", ready: {target, size: data.length, fingerprint}});
        break;
      }
      case "copy_poll": return stages.get(transfer_id);
      case "copy_commit": {
        const stage = stages.get(transfer_id);
        const path = stage.ready.target;
        if (path.endsWith("/first") && lostResponse) {
          await promise;
          await write(path, stage.data, {create_only: true});
          directCommits.push(path);
          lostResponse = false;
          throw new Error("Lost response");
        }
        await write(path, stage.data, {create_only: true});
        directCommits.push(path);
        stage.uploaded = stage.data.length;
        stage.batched = true;
        stage.state = "done";
        break;
      }
      case "copy_close": stages.delete(transfer_id); break;
      default: assert.fail("Unexpected RPC " + method);
    }
  };
  const reports = [];
  const newCopy = () => new FSmove(f.peer, {report: update => reports.push(update), direct: true,
    isOneDrive: path => path.startsWith(destination + "/")});
  await assert.rejects(newCopy().run(signal(), unexpectedConflict, {source, destination, batchContents: true}),
    /Lost response/);
  assert.equal(maxParallel, 3);
  const resumed = newCopy();
  const job = await resumed.load();
  assert.equal(job.next, 0);
  assert.equal(job.files[0].pending.target, destination + "/first");
  assert.deepEqual(job.completed, [[1, names.length]]);
  assert.equal(job.done.files, names.length - 1);
  assert.ok(reports.some(report => report.prepared > 0 && report.uploaded === 0));
  assert.ok(reports.some(report => report.waitingCheckpoint > 0));
  assert.ok(reports.some(report => report.uploaded > 0 && report.oneDriveRate > 0));
  const result = await resumed.run(signal(), unexpectedConflict);
  assert.equal(result.done.files, names.length);
  assert.equal(result.log.batchContents, true);
  assert.equal(result.log.batchedFiles, names.length - 1);
  assert.equal(directCommits.at(-1), destination + "/first");
  assert.deepEqual(directCommits.sort(), names.map(name => destination + "/" + name).sort());
  assert.deepEqual(f.commits, []);
});

test("direct OneDrive copy keeps source IDs and looks up destinations only on conflict", async () => {
  const f = fixture();
  f.directory(source + "/sub");
  f.directory(destination + "/sub");
  f.file(source + "/sub/fresh", "new");
  f.file(source + "/occupied", "source");
  f.file(destination + "/occupied", "existing data");
  const stages = new Map();
  const destinationLookups = [];
  const attempts = [];
  const call = f.peer.call;
  f.peer.call = async (method, params = {}) => {
    const {path, transfer_id} = params;
    switch (method) {
      case "copy_list":
        return Promise.all(params.folders.map(async folder => {
          if (folder.path === source + "/sub") assert.deepEqual(folder.entry_ids, ["id-sub"]);
          return (await call("list", folder)).map(entry => ({...entry, drive_id: "id-" + entry.name}));
        }));
      case "copy_stat":
        if (params.target_lookup) destinationLookups.push(path);
        else assert.ok(path === source || path === destination, "Unexpected metadata lookup: " + path);
        return call("stat", {path});
      case "copy_mkdir":
        assert.equal(params.optimistic, true);
        return call("mkdir", {path});
      case "copy_limit": return 3;
      case "copy_start": {
        const data = f.entries.get(params.source).data;
        const expected = params.source.endsWith("/fresh") ? ["id-sub", "id-fresh"] : ["id-occupied"];
        assert.deepEqual(params.entry_ids, expected);
        assert.equal(params.optimistic, true);
        assert.equal(params.create_only, true);
        assert.equal(params.before.size, data.length);
        attempts.push(params.target);
        const block = await crypto.subtle.digest("SHA-256", data);
        const fingerprint = encodeBytes(new Uint8Array(await crypto.subtle.digest("SHA-256", block)));
        stages.set(transfer_id, {state: "ready", bytes: data.length, data,
          ready: {target: params.target, size: data.length, fingerprint}});
        return;
      }
      case "copy_poll": return stages.get(transfer_id);
      case "copy_commit": {
        const stage = stages.get(transfer_id);
        try {
          await f.peer.writeFile(stage.ready.target, stage.data, {create_only: true});
          stage.state = "done";
        } catch (error) {
          stage.state = "failed";
          stage.error = {kind: error.name, message: error.message, operation: "write"};
        }
        return;
      }
      case "copy_close": stages.delete(transfer_id); return;
      case "copy_end": return assert.equal(stages.size, 0);
      default: return call(method, params);
    }
  };
  const choices = [];
  const copy = new FSmove(f.peer, {report() {}, direct: true, isOneDrive: path => path.startsWith(destination)});
  await copy.run(signal(), async ({target, overwrite}) => {
    assert.equal(overwrite, false);
    choices.push(target);
    return "rename";
  }, {source, destination});
  assert.deepEqual(choices, [destination + "/occupied"]);
  assert.deepEqual(destinationLookups.sort(),
    [destination + "/occupied", destination + "/occupied (1)", destination + "/sub"].sort());
  assert.deepEqual(attempts.sort(),
    [destination + "/occupied", destination + "/occupied (1)", destination + "/sub/fresh"].sort());
  assert.equal(decode(f.entries.get(destination + "/occupied").data), "existing data");
  assert.equal(decode(f.entries.get(destination + "/occupied (1)").data), "source");
  assert.equal(decode(f.entries.get(destination + "/sub/fresh").data), "new");
});

test("discard clears the job and leaves completed and pre-existing entries intact", async () => {
  const f = fixture();
  f.file(source + "/first", "done");
  f.file(source + "/second", "source");
  f.file(destination + "/second", "keep");
  const copy = f.newCopy();
  await copy.create(source, destination);
  const controller = new AbortController();
  await assert.rejects(copy.run(controller.signal, () => {
    controller.abort();
    throw controller.signal.reason;
  }), {name: "AbortError"});
  const reopened = f.newCopy();
  assert.ok(await reopened.load());
  const log = await reopened.discard();
  assert.equal(await reopened.load(), null);
  assert.equal(decode(f.entries.get(destination + "/first").data), "done");
  assert.equal(decode(f.entries.get(destination + "/second").data), "keep");
  assert.equal(log.outcome, "interrotta");
  archivedLog(f, log);
});

test("copy rejects destinations in the source and refuses a changed source file", async () => {
  const f = fixture();
  f.file(source + "/a", "initial");
  const copy = f.newCopy();
  await assert.rejects(copy.create(source, source + "/inside"), /fuori dalla sorgente/);
  await copy.create(source, destination);
  const list = f.peer.call;
  f.peer.call = async (method, params) => {
    const result = await list(method, params);
    if (method === "list") f.file(source + "/a", "changed");
    return result;
  };
  await assert.rejects(copy.run(signal(), unexpectedConflict), /sorgente cambiati \(versione\)/);
  assert.equal(f.entries.has(destination + "/a"), false);
});
