"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const {execFileSync} = require("node:child_process");
const {createSessionBridge, shellQuote, canonical, unwrap, defaultLocal} = require("../scripts/session_bridge.js");

const clone = value => JSON.parse(JSON.stringify(value));
const digest = value => ({sha256: crypto.createHash("sha256").update(value).digest("hex"), bytes: value.length});
const BASE = "a".repeat(40), TREE = "b".repeat(40), LOCAL = "c".repeat(40), COMMIT = "d".repeat(40);
const wrap = value => ({structuredContent: {content: JSON.stringify(value)}});

function fixture() {
  const plan = {format: "continuity-session", version: 1, batch_id: "bridge-test-001", repository: "owner/private-repo",
    branch: "production/bridge-test-001", expected_base: BASE, local_commit: LOCAL, source_tree: TREE,
    commit_message: "Continuity checkpoint batch bridge-test-001\n\nContinuity-Session: bridge-test-001\nContinuity-Tree: " + TREE,
    source_file_count: 1, source_bytes: 8, payload_sha256: "f".repeat(64), plan_sha256: "e".repeat(64)};
  const payload = {blobs: [], tree_elements: [{path: "CONTINUE_HERE.md", mode: "100644", type: "blob", content: "resume\n"}]};
  const state = {source_confirmed: false, backup_confirmed: false,
    source_action: {status: "uncertain", receipt: null}, backup_action: null};
  const calls = [], files = new Map(), saved = new Map();
  let journal, nextFile = 1, failUpload, failRef = false;
  let branch = BASE;
  const commits = new Map([[BASE, {sha: BASE, tree: {sha: "1".repeat(40)}, parents: [], message: "base"}]]);
  const local = {
    directory: "/private/session",
    plan: async () => clone(plan), payload: async () => clone(payload), status: async () => clone(state),
    journal: async (p, revision, value) => {
      if (!journal) journal = {revision: 0, plan_sha256: p.plan_sha256};
      if (value) {
        assert.equal(revision, journal.revision, "journal CAS");
        journal = {...clone(value), revision: revision + 1};
      }
      return clone(journal);
    },
    acceptSource: async obs => {
      calls.push("accept-source");
      assert.equal(obs.tree, TREE); assert.equal(obs.commit, COMMIT);
      assert.deepEqual(obs.parents, [BASE]); assert.equal(obs.message, plan.commit_message);
      if (!state.source_confirmed) {
        const result = {...obs, plan_sha256: plan.plan_sha256}; delete result.observed_at;
        state.source_action = {status: "confirmed", receipt: {observed_at: obs.observed_at, result}};
        state.source_confirmed = true;
      }
      return clone(state.source_action);
    },
    prepareBackup: async () => {
      calls.push("prepare-backup");
      assert.equal(state.source_confirmed, true);
      state.backup_action = {status: "uncertain", intent: {artifact_name: "Continuity-bridge-test-001.ccbackup"}};
      const target = "/private/session/Continuity-bridge-test-001.ccbackup";
      files.set(target, Buffer.from("synthetic complete database with both intents and source receipt"));
      const identity = digest(files.get(target));
      return {backup: {target, backup_sha256: identity.sha256, backup_bytes: identity.bytes}};
    },
    acceptBackup: async obs => {
      calls.push("accept-backup");
      assert.equal(state.source_confirmed, true); assert.ok(state.backup_action);
      const actual = digest(files.get(obs.retrieved_path));
      assert.equal(actual.sha256, obs.backup_sha256); assert.equal(actual.bytes, obs.backup_bytes);
      const result = {...obs, store_id: "store", snapshot_id: "snapshot", high_water_marks: {snapshots: 1},
        encrypted: true, retrieved_backup_verified: true, plan_sha256: plan.plan_sha256};
      delete result.retrieved_path; delete result.observed_at;
      state.backup_action = {...state.backup_action, status: "confirmed", receipt: {observed_at: obs.observed_at, result}};
      state.backup_confirmed = true;
      return clone(state.backup_action);
    },
    digest: async path => { assert.ok(files.has(path), path); return digest(files.get(path)); },
    writeJSON: async (path, value) => {
      const bytes = Buffer.from(canonical(value) + "\n");
      if (files.has(path)) assert.deepEqual(files.get(path), bytes, "immutable file changed");
      files.set(path, bytes); return {path};
    },
    readJSON: async path => JSON.parse(files.get(path)),
    upload: async path => {
      calls.push("upload:" + path.split("/").pop());
      if (failUpload === "before") { failUpload = null; throw new Error("upload result lost"); }
      const id = nextFile++;
      const result = {status: "succeeded", local_metadata_applied: true, file_name: path.split("/").pop(),
        file_id: "file_" + id, library_file_id: "libfile_" + id, current_version_number: 0};
      saved.set(result.file_id, {meta: result, bytes: Buffer.from(files.get(path))});
      if (failUpload === "after") { failUpload = null; throw new Error("upload result lost"); }
      return {results: [clone(result)]};
    },
    applyTransfer: async (transfer, path, expected) => {
      assert.equal(path, transfer.workspace_path);
      if (expected) assert.equal(digest(files.get(path)).sha256, expected);
      return {path};
    },
    downloadSearch: async (result, selection, destination) => {
      const selected = result.results[Number(selection)];
      const path = destination + "/" + selected.name;
      files.set(path, Buffer.from(saved.get(selected.file_id).bytes));
      return {files: [{local_path: path}], warnings: [], partial: false};
    }
  };
  const tools = {
    mcp__codex_apps__github_fetch: async ({url}) => {
      calls.push("get:" + url.split("/private-repo")[1]);
      if (url.endsWith("/private-repo")) return wrap({full_name: "owner/private-repo", private: true, default_branch: "main"});
      if (url.includes("/branches?")) return wrap(branch ? [{name: plan.branch, commit: {sha: branch}}] : []);
      const sha = url.split("/").pop(); assert.ok(commits.has(sha)); return wrap(clone(commits.get(sha)));
    },
    mcp__codex_apps__github_create_tree: async args => {
      calls.push("create-tree"); assert.equal(args.base_tree_sha, undefined); assert.deepEqual(args.tree_elements, payload.tree_elements);
      return {structuredContent: {tree_sha: TREE}};
    },
    mcp__codex_apps__github_create_commit: async args => {
      calls.push("create-commit");
      commits.set(COMMIT, {sha: COMMIT, tree: {sha: args.tree_sha}, parents: [{sha: args.parent_sha}], message: args.message});
      return {structuredContent: {commit_sha: COMMIT}};
    },
    mcp__codex_apps__github_update_ref: async args => {
      calls.push("update-ref"); assert.equal(args.force, false); assert.equal(args.expected_sha, branch);
      branch = args.sha;
      if (failRef) { failRef = false; throw new Error("branch acknowledgement lost"); }
      return {structuredContent: {sha: branch}};
    },
    mcp__codex_apps__github_create_branch: async args => {
      calls.push("create-branch"); assert.equal(branch, null); branch = args.sha;
      return {structuredContent: {sha: branch}};
    },
    mcp__codex_apps__library_prepare_materialize: async args => {
      calls.push("materialize"); const item = saved.get(args.items[0].file_id); assert.ok(item);
      assert.equal(args.items[0].library_file_id, item.meta.library_file_id);
      const path = args.destination.directory + "/" + item.meta.file_name;
      files.set(path, Buffer.from(item.bytes));
      return {structuredContent: {result: {transfers: [{workspace_path: path, library_file_id: item.meta.library_file_id}]}}};
    },
    mcp__codex_apps__library_search: async args => {
      calls.push("search");
      const name = JSON.parse(args.search_query[0].q);
      const results = [...saved.values()].filter(item => item.meta.file_name === name).map(item => ({
        ...clone(item.meta), name: item.meta.file_name, version_id: "0", size_bytes: item.bytes.length}));
      return {structuredContent: {structuredContent: {results, retrieval_title_results: []}}};
    }
  };
  const bridge = () => createSessionBridge(tools, {local, now: () => "2026-12-01T01:00:00Z"});
  return {plan, payload, state, local, tools, calls, files, saved, commits, bridge,
    setBranch: value => { branch = value; }, failRef: () => { failRef = true; }, failUpload: mode => { failUpload = mode; },
    loseJournal: () => { journal = undefined; }, journal: () => clone(journal), branch: () => branch};
}

test("full batch binds source, retrieves backup and preserves separate verified receipt", async () => {
  const f = fixture();
  const result = await f.bridge().run();
  assert.equal(result.complete, true); assert.equal(result.source.commit, COMMIT);
  assert.equal(f.state.backup_confirmed, true); assert.equal(f.journal().receipt.phase, "confirmed");
  assert.equal(f.calls.filter(x => x.startsWith("upload:")).length, 2);
  assert.ok(f.calls.indexOf("accept-source") < f.calls.indexOf("prepare-backup"));
  assert.ok(f.calls.indexOf("materialize") < f.calls.indexOf("accept-backup"));
  assert.equal(result.backup.backup.retrieved_backup_verified, true);
  assert.equal(f.calls.includes("create-branch"), false);
});

test("completed session reuses effects without another commit, branch change or upload", async () => {
  const f = fixture(); await f.bridge().run();
  const before = f.calls.filter(x => /^(create-|update-ref|upload:)/.test(x));
  const offset = f.calls.length;
  const again = await f.bridge().run(); assert.equal(again.complete, true);
  assert.deepEqual(f.calls.filter(x => /^(create-|update-ref|upload:)/.test(x)), before);
  assert.equal(f.calls.slice(offset).filter(x => x === "materialize").length, 2,
    "completed resume must retrieve the retained backup and its separate receipt");
  assert.equal(f.calls.slice(offset).filter(x => x === "accept-backup").length, 1);
});

test("completed session refuses success when its retained backup is unavailable", async () => {
  const f = fixture(); await f.bridge().run();
  const before = f.calls.filter(x => /^(create-|update-ref|upload:)/.test(x));
  const historicalReceipt = clone(f.state.backup_action.receipt);
  f.saved.delete("file_1");
  const materialize = f.tools.mcp__codex_apps__library_prepare_materialize;
  f.tools.mcp__codex_apps__library_prepare_materialize = async args =>
    args.items[0].file_id === "file_1" ? {isError: true} : materialize(args);
  await assert.rejects(f.bridge().run(), {code: "PROVIDER"});
  assert.deepEqual(f.state.backup_action.receipt, historicalReceipt,
    "failure must preserve the historical confirmation for reconciliation");
  assert.deepEqual(f.calls.filter(x => /^(create-|update-ref|upload:)/.test(x)), before);
});

test("completed session refuses changed retained backup bytes without replacing the artifact", async () => {
  const f = fixture(); await f.bridge().run();
  const before = f.calls.filter(x => /^(create-|update-ref|upload:)/.test(x));
  const historicalReceipt = clone(f.state.backup_action.receipt);
  const bytes = Buffer.from(f.saved.get("file_1").bytes); bytes[0] ^= 1;
  f.saved.get("file_1").bytes = bytes;
  const offset = f.calls.length;
  await assert.rejects(f.bridge().run());
  assert.equal(f.calls.slice(offset).includes("accept-backup"), false,
    "changed bytes must fail before local acceptance");
  assert.deepEqual(f.state.backup_action.receipt, historicalReceipt);
  assert.deepEqual(f.calls.filter(x => /^(create-|update-ref|upload:)/.test(x)), before);
});

test("lost branch acknowledgement is reconciled from authenticated marker and tree", async () => {
  const f = fixture(); f.failRef();
  await assert.rejects(f.bridge().publishSource(), /acknowledgement lost/);
  assert.equal(f.branch(), COMMIT); assert.equal(f.state.source_confirmed, false);
  const result = await f.bridge().publishSource();
  assert.equal(result.reconciled, true); assert.equal(f.state.source_confirmed, true);
  assert.equal(f.calls.filter(x => x === "update-ref").length, 1);
  assert.equal(f.calls.filter(x => x === "create-commit").length, 1);
});

test("new batch branch is created only after complete authenticated collection read", async () => {
  const f = fixture(); f.setBranch(null);
  await f.bridge().publishSource();
  assert.equal(f.calls.filter(x => x === "create-branch").length, 1);
  assert.equal(f.calls.filter(x => x === "update-ref").length, 0);
});

test("wrong created tree fails before commit and branch effects", async () => {
  const f = fixture(); f.tools.mcp__codex_apps__github_create_tree = async () => ({structuredContent: {sha: "2".repeat(40)}});
  await assert.rejects(f.bridge().publishSource(), {code: "REMOTE_OBJECT"});
  assert.equal(f.branch(), BASE); assert.equal(f.calls.includes("create-commit"), false);
});

test("same tree with a different parent or operation marker is not accepted", async () => {
  for (const field of ["parents", "message"]) {
    const f = fixture(); f.setBranch(COMMIT);
    const value = {sha: COMMIT, tree: {sha: TREE}, parents: [{sha: BASE}], message: f.plan.commit_message};
    value[field] = field === "parents" ? [{sha: "3".repeat(40)}] : "unrelated work";
    f.commits.set(COMMIT, value);
    await assert.rejects(f.bridge().publishSource(), {code: "REMOTE_CONFLICT"});
    assert.equal(f.calls.some(x => /^(create-|update-ref)/.test(x)), false);
    assert.equal(f.state.source_confirmed, false);
  }
});

test("concurrent branch change is preserved and never force overwritten", async () => {
  const f = fixture();
  const create = f.tools.mcp__codex_apps__github_create_commit;
  f.tools.mcp__codex_apps__github_create_commit = async args => {
    const result = await create(args); const other = "4".repeat(40);
    f.commits.set(other, {sha: other, tree: {sha: "5".repeat(40)}, parents: [{sha: BASE}], message: "other contributor"});
    f.setBranch(other); return result;
  };
  await assert.rejects(f.bridge().publishSource(), {code: "REMOTE_CONFLICT"});
  assert.equal(f.branch(), "4".repeat(40)); assert.equal(f.calls.includes("update-ref"), false);
});

test("lost backup upload acknowledgement reconciles saved bytes without another upload", async () => {
  const f = fixture(); await f.bridge().publishSource(); f.failUpload("after");
  await assert.rejects(f.bridge().preserveBackup(), /result lost/);
  assert.equal(f.journal().backup.phase, "attempted");
  await f.bridge().preserveBackup();
  assert.equal(f.state.backup_confirmed, true);
  assert.equal(f.calls.filter(x => x.startsWith("upload:")).length, 1);
  assert.ok(f.calls.includes("search"));
});

test("empty reconciliation search never authorizes a retry of an unknown upload", async () => {
  const f = fixture(); await f.bridge().publishSource(); f.failUpload("before");
  await assert.rejects(f.bridge().preserveBackup(), /result lost/);
  await assert.rejects(f.bridge().preserveBackup(), {code: "UPLOAD_UNCERTAIN"});
  assert.equal(f.calls.filter(x => x.startsWith("upload:")).length, 1);
  assert.equal(f.state.backup_confirmed, false);
});

test("uploaded artifact metadata requires an explicit integer or canonical decimal version", async () => {
  const invalid = [undefined, null, "", true, false, " 0", "0 ", "+1", "01", "1.0", "1e0", "-1",
    "9007199254740992", -1, 0.5, NaN, Infinity, Number.MAX_SAFE_INTEGER + 1, {}, []];
  for (const field of ["current_version_number", "version_id"]) {
    for (const version of invalid) {
      const f = fixture(); await f.bridge().publishSource();
      const upload = f.local.upload;
      f.local.upload = async path => {
        const result = await upload(path);
        delete result.results[0].current_version_number;
        delete result.results[0].version_id;
        if (version !== undefined) result.results[0][field] = version;
        return result;
      };
      await assert.rejects(f.bridge().preserveBackup(), {code: "PROVIDER_SHAPE"},
        field + " must reject " + String(version));
      assert.equal(f.state.backup_confirmed, false);
      assert.equal(f.journal().backup.phase, "attempted");
      assert.equal(f.calls.filter(x => x.startsWith("upload:")).length, 1);
    }
  }
});

test("lost-ack reconciliation rejects invalid version metadata without repeating an upload", async () => {
  for (const version of [undefined, null, "", true, false, "1.0", " 1", "01"]) {
    const f = fixture(); await f.bridge().publishSource(); f.failUpload("after");
    await assert.rejects(f.bridge().preserveBackup(), /result lost/);
    const search = f.tools.mcp__codex_apps__library_search;
    f.tools.mcp__codex_apps__library_search = async args => {
      const result = await search(args);
      for (const item of result.structuredContent.structuredContent.results) {
        delete item.current_version_number;
        delete item.version_id;
        if (version !== undefined) item.version_id = version;
      }
      return result;
    };
    await assert.rejects(f.bridge().preserveBackup(), {code: "PROVIDER_SHAPE"});
    assert.equal(f.state.backup_confirmed, false);
    assert.equal(f.calls.filter(x => x.startsWith("upload:")).length, 1);
  }
});

test("documented integer and decimal-string version forms preserve their exact values", async () => {
  for (const field of ["current_version_number", "version_id"]) {
    for (const version of [0, 7, "0", "7"]) {
      const f = fixture(); await f.bridge().publishSource();
      const upload = f.local.upload;
      f.local.upload = async path => {
        const result = await upload(path);
        delete result.results[0].current_version_number;
        result.results[0][field] = version;
        return result;
      };
      const result = await f.bridge().preserveBackup();
      assert.equal(result.backup.version, Number(version));
      assert.equal(f.state.backup_confirmed, true);
    }
  }
});

test("restored backup intent plus no local journal reconciles instead of exporting or uploading", async () => {
  const f = fixture(); await f.bridge().run();
  const effects = f.calls.filter(x => /^(create-|update-ref|upload:|prepare-backup)/.test(x));
  f.state.backup_confirmed = false; f.state.backup_action = {status: "uncertain", intent: {artifact_name: "Continuity-bridge-test-001.ccbackup"}};
  f.loseJournal(); f.files.clear();
  const resumed = await f.bridge().run(); assert.equal(resumed.complete, true);
  assert.deepEqual(f.calls.filter(x => /^(create-|update-ref|upload:|prepare-backup)/.test(x)), effects);
  assert.equal(f.journal().receipt.phase, "confirmed");
});

test("restored journal absence and missing sidecar stops instead of inventing another write", async () => {
  const f = fixture(); await f.bridge().publishSource(); await f.bridge().preserveBackup();
  f.loseJournal();
  await assert.rejects(f.bridge().preserveReceipt(), {code: "UPLOAD_UNCERTAIN"});
  assert.equal(f.calls.filter(x => x.startsWith("upload:")).length, 1);
});

test("ambiguous saved backup names cannot be silently selected", async () => {
  const f = fixture(); await f.bridge().publishSource(); f.failUpload("after");
  await assert.rejects(f.bridge().preserveBackup());
  const first = f.saved.get("file_1");
  f.saved.set("file_2", {meta: {...first.meta, file_id: "file_2", library_file_id: "libfile_2"}, bytes: first.bytes});
  await assert.rejects(f.bridge().preserveBackup(), {code: "UPLOAD_UNCERTAIN"});
  assert.equal(f.calls.filter(x => x.startsWith("upload:")).length, 1);
});

test("corrupted retrieved archive is rejected before local confirmation", async () => {
  const f = fixture(); await f.bridge().publishSource();
  const transfer = f.tools.mcp__codex_apps__library_prepare_materialize;
  f.tools.mcp__codex_apps__library_prepare_materialize = async args => {
    const value = await transfer(args); const path = value.structuredContent.result.transfers[0].workspace_path;
    f.files.set(path, Buffer.from("corrupted")); return value;
  };
  await assert.rejects(f.bridge().preserveBackup());
  assert.equal(f.state.backup_confirmed, false); assert.equal(f.calls.includes("accept-backup"), false);
});

test("default branch publication is rejected before any provider call", async () => {
  const f = fixture(); f.plan.branch = "main";
  await assert.rejects(f.bridge().publishSource(), {code: "PLAN"});
  assert.deepEqual(f.calls, []);
});

test("POSIX quoting preserves metacharacters instead of executing substitutions", () => {
  const value = "a'\"`$(printf should-not-execute)`\nline2\\end";
  const actual = execFileSync("sh", ["-c", "printf %s " + shellQuote(value)], {encoding: "utf8"});
  assert.equal(actual, value);
});

test("nested connector wrappers normalize JSON but error envelopes do not become evidence", () => {
  assert.deepEqual(unwrap({structuredContent: {structuredContent: {results: []}}}), {results: []});
  assert.deepEqual(unwrap(wrap({sha: BASE})), {sha: BASE});
  assert.throws(() => unwrap({isError: true, structuredContent: {sha: BASE}}), {code: "PROVIDER"});
});

test("authenticated public or default-branch destination is rejected before source mutation", async () => {
  for (const response of [{full_name: "owner/private-repo", private: false, default_branch: "main"},
    {full_name: "owner/private-repo", private: true, default_branch: "production/bridge-test-001"}]) {
    const f = fixture(), original = f.tools.mcp__codex_apps__github_fetch;
    f.tools.mcp__codex_apps__github_fetch = async args => args.url.endsWith("/private-repo") ? wrap(response) : original(args);
    await assert.rejects(f.bridge().publishSource(), {code: "DESTINATION"});
    assert.equal(f.calls.some(x => /^(create-|update-ref)/.test(x)), false);
  }
});

test("conflicting materialization file identities never become confirmed receipts", async () => {
  const f = fixture(); await f.bridge().publishSource();
  const original = f.tools.mcp__codex_apps__library_prepare_materialize;
  f.tools.mcp__codex_apps__library_prepare_materialize = async args => {
    const result = await original(args); result.structuredContent.result.transfers[0].file_id = "file_wrong"; return result;
  };
  await assert.rejects(f.bridge().preserveBackup(), {code: "PROVIDER_IDENTITY"});
  assert.equal(f.state.backup_confirmed, false);
});

function subprocessLocal(temp, extra = {}) {
  const checkout = path.resolve(__dirname, "..");
  const directory = path.join(temp, "private-session"); fs.mkdirSync(directory, {mode: 0o700});
  const tools = {exec_command: async args => {
    try {
      const output = execFileSync("/bin/bash", ["-c", args.cmd], {cwd: args.workdir,
        env: {...process.env, PYTHONOPTIMIZE: "1"}, encoding: "utf8", maxBuffer: 2 * 1024 * 1024,
        stdio: ["pipe", "pipe", "pipe"]});
      assert.ok(Buffer.byteLength(output) < 100000, "bounded tool result");
      return {output, exit_code: 0};
    } catch (error) { return {output: String(error.stdout || ""), exit_code: error.status || 1}; }
  }};
  return {directory, local: defaultLocal(tools, {checkout, workspaceRoot: temp,
    planPath: path.join(directory, "plan.json"), storePath: path.join(temp, "store.sqlite3"), ...extra})};
}

test("real subprocess reader preserves bounded dense Unicode and hostile-looking filenames", async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "continuity-bridge-"));
  try {
    const {local, directory} = subprocessLocal(temp);
    const value = {text: "𠜎漢字\u0001'$(printf no)`\n".repeat(200)};
    const file = path.join(directory, "quotes'$(echo no).json"); fs.writeFileSync(file, JSON.stringify(value), {mode: 0o600});
    const sha = digest(fs.readFileSync(file)).sha256;
    assert.deepEqual(await local.readJSON(file, 65536, sha), value);
    await assert.rejects(local.readJSON(file, 65536, "0".repeat(64)), {code: "LOCAL_DIGEST"});
  } finally { fs.rmSync(temp, {recursive: true, force: true}); }
});

test("real journal CAS remains enforced when Python optimization disables assert statements", async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "continuity-bridge-"));
  try {
    const {local} = subprocessLocal(temp); const p = {plan_sha256: "e".repeat(64)};
    const first = await local.journal(p); assert.equal(first.revision, 0);
    const second = await local.journal(p, 0, {...first, effect: "attempted"}); assert.equal(second.revision, 1);
    await assert.rejects(local.journal(p, 0, {...first, effect: "duplicate"}), {code: "LOCAL"});
    assert.equal((await local.journal(p)).effect, "attempted");
  } finally { fs.rmSync(temp, {recursive: true, force: true}); }
});

test("actual helper invocation accepts path stdout and sends relative recovery destination", async () => {
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "continuity-bridge-"));
  try {
    const transfer = path.join(temp, "transfer helper.py"), download = path.join(temp, "download helper.py");
    fs.writeFileSync(transfer, "import sys,json\nt=json.load(sys.stdin)\nprint(sys.argv[2])\n");
    fs.writeFileSync(download, "import sys,json,os\nx=json.load(sys.stdin)\nif os.path.isabs(x['destination']): raise ValueError('relative destination required')\nprint(json.dumps({'directory':os.path.abspath(x['destination']),'files':[],'partial':False}))\n");
    const {local, directory} = subprocessLocal(temp, {transferHelperPath: transfer, downloadHelperPath: download});
    assert.deepEqual(await local.applyTransfer({workspace_path: path.join(directory, "file")}, "unused", "e".repeat(64)), {completed: true});
    const result = await local.downloadSearch({results: []}, "000", path.join(directory, "retrieved"));
    assert.equal(result.directory, path.join(directory, "retrieved"));
  } finally { fs.rmSync(temp, {recursive: true, force: true}); }
});
