/*
 * Authenticated active-session bridge. No credentials, HTTP client, Node APIs,
 * or host-specific Library code are embedded here. Evaluate this file in code
 * mode to obtain createSessionBridge, or require it from CommonJS tests.
 *
 * Authority comes from the caller's supplied tools and explicit configuration.
 * The Python session plan fixes the repository, batch branch, tree and parent.
 * This bridge never promotes main. Interrupted Library writes are reconciled,
 * never repeated on the strength of an empty search result.
 */
(function () {
  "use strict";

  class BridgeError extends Error {
    constructor(code, message) { super(message); this.name = "BridgeError"; this.code = code; }
  }
  const fail = (code, message) => { throw new BridgeError(code, message); };
  const oid = value => typeof value === "string" && /^[0-9a-f]{40}$/.test(value);
  const hash = value => typeof value === "string" && /^[0-9a-f]{64}$/.test(value);
  const quote = value => "'" + String(value).replace(/'/g, "'\\''") + "'";
  const canonical = value => JSON.stringify(value, function (_key, item) {
    if (item && typeof item === "object" && !Array.isArray(item)) {
      return Object.fromEntries(Object.keys(item).sort().map(key => [key, item[key]]));
    }
    return item;
  });
  function absolute(value, label) {
    if (typeof value !== "string" || !value.startsWith("/") || value.includes("\0") || value.length > 4096) {
      fail("CONFIG", label + " must be an explicit absolute path");
    }
    return value;
  }
  function unwrap(result) {
    if (!result || result.isError) fail("PROVIDER", "The connected service rejected the operation");
    let value = result;
    for (let i = 0; i < 5 && value && typeof value === "object" && value.structuredContent; i++) {
      value = value.structuredContent;
      if (value.isError) fail("PROVIDER", "The connected service rejected the operation");
    }
    if (typeof value.content === "string") {
      try { value = JSON.parse(value.content); } catch (_) { fail("PROVIDER_SHAPE", "Expected structured service JSON"); }
    }
    return value;
  }
  function returnedSha(value) {
    const sha = value.sha || value.commit_sha || value.tree_sha || value.blob_sha ||
      (value.commit && value.commit.sha) || (value.tree && value.tree.sha);
    if (!oid(sha)) fail("PROVIDER_SHAPE", "Service did not return a complete Git object identity");
    return sha;
  }
  function locator(item) {
    const rawVersion = item.current_version_number === undefined ? item.version_id : item.current_version_number;
    // Provider versions are integers or canonical decimal strings. Coercing
    // null, booleans or an empty string would invent a version instead of
    // preserving one actually returned by the service.
    const version = typeof rawVersion === "number" ? rawVersion :
      typeof rawVersion === "string" && /^(0|[1-9][0-9]*)$/.test(rawVersion) ? Number(rawVersion) : NaN;
    const name = item.file_name || item.name;
    if (!/^libfile_[A-Za-z0-9_-]+$/.test(item.library_file_id || "") ||
        !/^file_[A-Za-z0-9_-]+$/.test(item.file_id || "") ||
        !Number.isSafeInteger(version) || version < 0 || typeof name !== "string" ||
        !name || name.includes("/") || name.includes("\0")) {
      fail("PROVIDER_SHAPE", "Saved artifact lacks exact file identities, name or version");
    }
    return {library_file_id: item.library_file_id, file_id: item.file_id, file_name: name, version};
  }

  /* The default local adapter uses the installed package/CLI and the CURRENT
   * helper paths resolved by the caller from the current Library skill. All
   * shell arguments are POSIX quoted. JSON stdin is sent with EOF in one call.
   * Raw helper output is never returned in an error or saved to the journal. */
  function defaultLocal(tools, config) {
    const python = config.python || "python3";
    if (typeof python !== "string" || python.includes("\0")) fail("CONFIG", "Invalid Python executable");
    const checkout = absolute(config.checkout, "checkout");
    const planPath = absolute(config.planPath, "planPath");
    const storePath = absolute(config.storePath, "storePath");
    const directory = planPath.slice(0, planPath.lastIndexOf("/"));
    const left = checkout.split("/"), right = directory.split("/");
    let common = 0;
    while (common < Math.min(left.length, right.length) && left[common] === right[common]) common++;
    const workspaceRoot = config.workspaceRoot ? absolute(config.workspaceRoot, "workspaceRoot") : left.slice(0, common).join("/");
    let sequence = 0;
    async function exec(command, label, timeout = 180000, workdir = checkout) {
      const started = Date.now();
      let result = await tools.exec_command({cmd: command, workdir,
        yield_time_ms: 1000, max_output_tokens: 10000});
      let output = result.output || "";
      while (result.session_id && Date.now() - started < timeout) {
        result = await tools.write_stdin({session_id: result.session_id, chars: "", yield_time_ms: 1000,
          max_output_tokens: 10000});
        output += result.output || "";
        if (output.length > 200000) fail("LOCAL_OUTPUT", label + " exceeded its output bound");
      }
      if (result.session_id) fail("LOCAL_UNCERTAIN", label + " is still running; reconcile before retrying");
      if (result.exit_code !== 0) fail("LOCAL", label + " failed; inspect the private local diagnostic if needed");
      return output;
    }
    const command = args => [python, ...args].map(quote).join(" ");
    async function py(source, args = [], input) {
      let cmd = command(["-c", source, ...args]);
      if (input !== undefined) {
        // JSON.stringify emits one physical line. The delimiter cannot occur
        // on a line by itself even when the original value contains newlines.
        cmd += " <<'CONTINUITY_JSON_EOF'\n" + JSON.stringify(input) + "\nCONTINUITY_JSON_EOF";
      }
      const out = await exec(cmd, "Local session operation");
      try { return JSON.parse(out); } catch (_) { fail("LOCAL_JSON", "Local session result was not complete JSON"); }
    }
    async function readJSON(path, maximum = 65536, expectedDigest) {
      const inspect = "import os,stat,sys,json,hashlib\np=sys.argv[1]; n=int(sys.argv[2]); fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)\nwith os.fdopen(fd,'rb') as f:\n s=os.fstat(f.fileno())\n if not stat.S_ISREG(s.st_mode): raise ValueError('Input is not regular')\n b=f.read(n+1)\nif len(b)>n: raise ValueError('Input exceeds bound')\nt=b.decode('utf-8'); print(json.dumps({'length':len(t),'sha256':hashlib.sha256(b).hexdigest()}))";
      const meta = await py(inspect, [path, maximum]);
      if (expectedDigest && meta.sha256 !== expectedDigest) fail("LOCAL_DIGEST", "Frozen session file checksum changed");
      if (!Number.isSafeInteger(meta.length) || meta.length < 1 || meta.length > maximum) fail("LOCAL_BOUND", "Invalid session file size");
      const reader = "import os,stat,sys,json,hashlib\nfd=os.open(sys.argv[1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)\nwith os.fdopen(fd,'rb') as f:\n if not stat.S_ISREG(os.fstat(f.fileno()).st_mode): raise ValueError('Input is not regular')\n b=f.read(int(sys.argv[2])+1)\nif len(b)>int(sys.argv[2]) or hashlib.sha256(b).hexdigest()!=sys.argv[5]: raise ValueError('Input changed or exceeds bound')\nt=b.decode('utf-8'); start=int(sys.argv[3]); print(json.dumps(t[start:start+int(sys.argv[4])],ensure_ascii=False))";
      let text = "";
      for (let start = 0; start < meta.length; start += 8192) {
        const calls = [];
        for (let offset = start; offset < Math.min(start + 8192, meta.length); offset += 2048) {
          calls.push(py(reader, [path, maximum, offset, 2048, meta.sha256]));
        }
        const parts = await Promise.allSettled(calls);
        for (const item of parts) {
          if (item.status !== "fulfilled") throw item.reason;
          text += item.value;
        }
      }
      try { return JSON.parse(text); } catch (_) { fail("LOCAL_JSON", "Frozen session JSON is invalid"); }
    }
    async function writeJSON(path, value) {
      return py("import sys,json\nfrom pathlib import Path\nfrom continuity_checkpoint.session import _write_once\np=Path(sys.argv[1]); d=json.load(sys.stdin); _write_once(p,(json.dumps(d,sort_keys=True,separators=(',',':'),ensure_ascii=False)+'\\n').encode()); print(json.dumps({'path':str(p)}))", [path], value);
    }
    async function cli(args, observation) {
      if (observation !== undefined) {
        const path = directory + "/observation-" + Date.now() + "-" + (++sequence) + ".json";
        await writeJSON(path, observation);
        args = [...args, "--observation", path];
      }
      const out = await exec(command(["-m", "continuity_checkpoint", "--store", storePath, ...args]), "Session CLI");
      try { return JSON.parse(out); } catch (_) { fail("LOCAL_JSON", "Session CLI returned incomplete JSON"); }
    }
    async function helper(path, args, input, label, jsonOutput = true, workdir = checkout) {
      absolute(path, label + " helper");
      const outputPath = directory + "/helper-result-" + Date.now() + "-" + (++sequence) + ".json";
      const cmd = command([path, ...args]) + " > " + quote(outputPath) +
        " <<'CONTINUITY_JSON_EOF'\n" + JSON.stringify(input) + "\nCONTINUITY_JSON_EOF";
      await exec(cmd, label, 180000, workdir);
      return jsonOutput ? readJSON(outputPath, 1048576) : {completed: true};
    }
    const journalProgram = "import os,sys,json,fcntl,stat,tempfile\nfrom pathlib import Path\np=Path(sys.argv[1]); req=json.load(sys.stdin); lock=os.open(str(p)+'.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)\nwith os.fdopen(lock,'r+') as guard:\n if not stat.S_ISREG(os.fstat(guard.fileno()).st_mode): raise ValueError('Journal lock is not regular')\n fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)\n if p.exists() or p.is_symlink():\n  fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)\n  with os.fdopen(fd,'rb') as f:\n   if not stat.S_ISREG(os.fstat(f.fileno()).st_mode): raise ValueError('Journal is not regular')\n   b=f.read(1048577)\n  if len(b)>1048576: raise ValueError('Journal exceeds bound')\n  current=json.loads(b)\n else: current={'revision':0,'plan_sha256':req['plan_sha256']}\n if current.get('plan_sha256')!=req['plan_sha256']: raise ValueError('Journal belongs to another plan')\n if req['operation']=='write':\n  if current['revision']!=req['expected_revision']: raise ValueError('Concurrent bridge journal update')\n  new=req['value']\n  if new['plan_sha256']!=req['plan_sha256']: raise ValueError('Journal plan changed')\n  new['revision']=current['revision']+1\n  fd,tmp=tempfile.mkstemp(prefix='.bridge-',dir=p.parent)\n  try:\n   with os.fdopen(fd,'w') as f: json.dump(new,f,sort_keys=True); f.flush(); os.fsync(f.fileno())\n   os.replace(tmp,p); d=os.open(p.parent,os.O_RDONLY|os.O_DIRECTORY); os.fsync(d); os.close(d)\n  finally:\n   if os.path.exists(tmp): os.unlink(tmp)\n  current=new\n print(json.dumps(current))";
    return {
      directory,
      plan: () => readJSON(planPath),
      payload: plan => readJSON(directory + "/source-payload.json", 64 * 1024 * 1024, plan.payload_sha256),
      status: () => cli(["session-status", "--plan", planPath]),
      acceptSource: observation => cli(["session-accept-source", "--plan", planPath], observation),
      prepareBackup: plan => cli(["session-backup", "--plan", planPath, "--workspace", checkout, "--target",
        directory + "/Continuity-" + plan.batch_id + ".ccbackup", ...(config.keyPath ? ["--key-file", absolute(config.keyPath, "keyPath")] : [])]),
      acceptBackup: observation => cli(["session-accept-backup", "--plan", planPath,
        ...(config.keyPath ? ["--key-file", absolute(config.keyPath, "keyPath")] : [])], observation),
      journal: (plan, expected, value) => py(journalProgram, [directory + "/bridge-state.json"],
        {operation: value ? "write" : "read", plan_sha256: plan.plan_sha256, expected_revision: expected, value}),
      writeJSON, readJSON,
      digest: path => py("import os,sys,stat,hashlib,json\nf=os.open(sys.argv[1],os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)\nh=hashlib.sha256(); n=0\nwith os.fdopen(f,'rb') as p:\n if not stat.S_ISREG(os.fstat(p.fileno()).st_mode): raise ValueError('Input is not regular')\n while b:=p.read(1048576):\n  n+=len(b)\n  if n>1073741824: raise ValueError('Input exceeds bound')\n  h.update(b)\nprint(json.dumps({'sha256':h.hexdigest(),'bytes':n}))", [path]),
      upload: path => helper(config.uploadHelperPath, [], {uploads: [{local_path: path, purpose: "create_library_file"}]}, "Library upload"),
      applyTransfer: (transfer, destination, expected) => helper(config.transferHelperPath,
        [transfer.workspace_path ? "apply-xattrs" : "materialize", transfer.workspace_path || destination,
          ...(expected ? ["--expected-sha256", expected] : [])], transfer, "Library materialization", false),
      downloadSearch: (result, selection, destination) => {
        if (!workspaceRoot || workspaceRoot === "/" || !destination.startsWith(workspaceRoot + "/")) {
          fail("CONFIG", "Recovery download requires its explicit workspace root");
        }
        const relative = destination.slice(workspaceRoot.length + 1);
        if (relative.split("/").some(part => !part || part === "." || part === "..")) fail("CONFIG", "Invalid recovery destination");
        return helper(config.downloadHelperPath, [], {result, selection, destination: relative},
          "Library recovery lookup download", true, workspaceRoot);
      }
    };
  }

  function createSessionBridge(tools, config) {
    if (!tools || !config) fail("CONFIG", "Explicit tools and session configuration are required");
    const local = config.local || defaultLocal(tools, config);
    const now = config.now || (() => new Date().toISOString());
    let plan, journal;
    async function load() {
      if (!plan) {
        plan = await local.plan();
        if (plan.format !== "continuity-session" || plan.version !== 1 || !hash(plan.plan_sha256) ||
            !hash(plan.payload_sha256) || !oid(plan.source_tree) || !oid(plan.expected_base) ||
            !/^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$/.test(plan.batch_id || "") ||
            !/^[A-Za-z0-9][A-Za-z0-9._-]*\/[A-Za-z0-9][A-Za-z0-9._-]*$/.test(plan.repository || "") ||
            typeof plan.branch !== "string" || /^(main|master|HEAD)$/.test(plan.branch) ||
            !/^[A-Za-z0-9][A-Za-z0-9._/-]*$/.test(plan.branch) || plan.branch.includes("..")) {
          fail("PLAN", "Invalid frozen session destination or identity");
        }
        await local.status(); // Python validates the sealed plan and immutable store binding.
        journal = await local.journal(plan);
      }
      return plan;
    }
    async function record(patch) {
      journal = await local.journal(plan, journal.revision, {...journal, ...patch});
    }
    async function get(path) {
      return unwrap(await tools.mcp__codex_apps__github_fetch({url: "https://api.github.com/repos/" + plan.repository + path}));
    }
    async function head() {
      // The complete paged collection gives an authenticated absence observation;
      // a 404 alone can also mean missing access and must not authorize a write.
      for (let page = 1; page <= 100; page++) {
        const branches = await get("/branches?per_page=100&page=" + page);
        if (!Array.isArray(branches) || branches.length > 100) fail("PROVIDER_SHAPE", "Invalid branch collection");
        const matches = branches.filter(item => item.name === plan.branch);
        if (matches.length > 1) fail("PROVIDER_SHAPE", "Ambiguous branch collection");
        if (matches.length) {
          if (!matches[0].commit || !oid(matches[0].commit.sha)) fail("PROVIDER_SHAPE", "Invalid branch head");
          return matches[0].commit.sha;
        }
        if (branches.length < 100) return null;
      }
      fail("REMOTE_BOUND", "Branch listing exceeded the supported bound; no write attempted");
    }
    async function commit(sha) {
      const value = await get("/git/commits/" + sha);
      if (value.sha !== sha || !value.tree || !oid(value.tree.sha) || !Array.isArray(value.parents)) {
        fail("PROVIDER_SHAPE", "Commit readback does not match its requested identity");
      }
      return value;
    }
    function matches(value) {
      return value.tree.sha === plan.source_tree && value.parents.length === 1 &&
        value.parents[0].sha === plan.expected_base && value.message === plan.commit_message;
    }
    async function observe(sha) {
      const value = await commit(sha);
      if (!matches(value)) fail("REMOTE_CONFLICT", "Batch branch contains a different tree, parent or operation marker");
      if (await head() !== sha) fail("REMOTE_CHANGED", "Batch branch changed during authenticated readback");
      return {repository: plan.repository, branch: plan.branch, commit: sha, tree: value.tree.sha,
        parents: value.parents.map(parent => parent.sha), message: value.message,
        observed_at: now(), transport: "authenticated_github_connector"};
    }
    async function publishSource() {
      await load();
      const repository = await get("");
      if (typeof repository.full_name !== "string" || repository.full_name.toLowerCase() !== plan.repository.toLowerCase() ||
          repository.private !== true || typeof repository.default_branch !== "string" || repository.default_branch === plan.branch) {
        fail("DESTINATION", "Session publication requires its authenticated private repository and a non-default batch branch");
      }
      let current = await head();
      if (current && current !== plan.expected_base) {
        const observation = await observe(current);
        const action = await local.acceptSource(observation);
        await record({source: {phase: "confirmed", observation: action.receipt ? action.receipt.result : observation}});
        return {reconciled: true, commit: current, tree: plan.source_tree, action};
      }
      const status = await local.status();
      if (status.source_confirmed) fail("REMOTE_CHANGED", "Previously confirmed source is no longer at the expected batch branch");
      await commit(plan.expected_base); // authenticate the intended parent before preparing objects
      const payload = await local.payload(plan);
      if (!payload || !Array.isArray(payload.blobs) || !Array.isArray(payload.tree_elements) ||
          payload.tree_elements.length !== plan.source_file_count || payload.tree_elements.length > 2000) {
        fail("PAYLOAD", "Frozen source payload does not match its bounded plan");
      }
      for (const blob of payload.blobs) {
        const created = unwrap(await tools.mcp__codex_apps__github_create_blob({repository_full_name: plan.repository,
          content: blob.content, encoding: "base64"}));
        if (returnedSha(created) !== blob.sha) fail("REMOTE_OBJECT", "Created binary blob identity differs from its frozen source");
      }
      const tree = unwrap(await tools.mcp__codex_apps__github_create_tree({repository_full_name: plan.repository,
        tree_elements: payload.tree_elements}));
      if (returnedSha(tree) !== plan.source_tree) fail("REMOTE_OBJECT", "Created tree differs from the frozen source; branch was not changed");
      const prepared = unwrap(await tools.mcp__codex_apps__github_create_commit({repository_full_name: plan.repository,
        parent_sha: plan.expected_base, tree_sha: plan.source_tree, message: plan.commit_message}));
      const createdSha = returnedSha(prepared);
      if (!matches(await commit(createdSha))) fail("REMOTE_OBJECT", "Prepared commit did not preserve the frozen source contract");
      await record({source: {phase: "ref_pending", commit: createdSha}});
      current = await head();
      if (current && current !== plan.expected_base) {
        const observation = await observe(current);
        const action = await local.acceptSource(observation);
        await record({source: {phase: "confirmed", observation: action.receipt ? action.receipt.result : observation}});
        return {reconciled: true, commit: current, tree: plan.source_tree, action};
      }
      // A lost acknowledgement leaves ref_pending. The next invocation reads
      // the remote before any branch mutation; it does not infer a failed write.
      if (current === null) {
        unwrap(await tools.mcp__codex_apps__github_create_branch({repository_full_name: plan.repository,
          branch_name: plan.branch, sha: createdSha}));
      } else {
        unwrap(await tools.mcp__codex_apps__github_update_ref({repository_full_name: plan.repository,
          branch_name: plan.branch, sha: createdSha, expected_sha: plan.expected_base, force: false}));
      }
      const observation = await observe(createdSha);
      const action = await local.acceptSource(observation);
      await record({source: {phase: "confirmed", observation: action.receipt ? action.receipt.result : observation}});
      return {reconciled: false, commit: createdSha, tree: plan.source_tree, action};
    }

    async function materialize(saved, expected) {
      const destination = local.directory + "/retrieved-" + saved.file_id;
      const raw = await tools.mcp__codex_apps__library_prepare_materialize({items: [{file_id: saved.file_id,
        file_name: saved.file_name, library_file_id: saved.library_file_id}], destination: {directory: destination}});
      const response = unwrap(raw);
      const transfers = response.transfers || (response.result && response.result.transfers);
      if (!Array.isArray(transfers) || transfers.length !== 1) fail("PROVIDER_SHAPE", "Expected one exact saved-version transfer");
      const transfer = transfers[0];
      for (const key of ["file_id", "library_file_id"]) {
        if (transfer[key] !== undefined && transfer[key] !== saved[key]) fail("PROVIDER_IDENTITY", "Transfer returned a different saved file identity");
      }
      const path = transfer.workspace_path || destination + "/" + saved.file_name;
      await local.applyTransfer(transfer, path, expected);
      const measured = await local.digest(path);
      if (expected && measured.sha256 !== expected) fail("BACKUP_DIGEST", "Retrieved bytes do not match the intended artifact");
      return {path, ...measured};
    }
    async function lookup(name, expected) {
      const raw = await tools.mcp__codex_apps__library_search({search_query: [{q: '"' + name + '"', search_title_only: true}], top_k: 100});
      const result = unwrap(raw);
      const items = Array.isArray(result.results) ? result.results : [];
      const titleItems = Array.isArray(result.retrieval_title_results) ? result.retrieval_title_results : [];
      const exact = [...items, ...titleItems].map((item, index) => ({item, index})).filter(({item}) => (item.name || item.file_name) === name);
      // Results can be incomplete. No match is NEVER permission to retry a write.
      if (exact.length !== 1) fail("UPLOAD_UNCERTAIN", "Saved artifact lookup is absent or ambiguous; reconcile the original write before retrying");
      const saved = locator(exact[0].item);
      const destination = local.directory + "/lookup-" + saved.file_id;
      const downloaded = await local.downloadSearch(result, String(exact[0].index).padStart(3, "0"), destination);
      if (downloaded.partial || (downloaded.warnings && downloaded.warnings.length)) fail("TRANSFER_PARTIAL", "Recovery download did not fully complete");
      const files = downloaded.files;
      if (!Array.isArray(files) || files.length !== 1) fail("PROVIDER_SHAPE", "Recovery download did not return one file");
      const item = files[0];
      if (item && typeof item === "object") {
        for (const key of ["file_id", "library_file_id"]) {
          if (item[key] !== undefined && item[key] !== saved[key]) fail("PROVIDER_IDENTITY", "Recovery download returned a different saved file identity");
        }
      }
      const path = typeof item === "string" ? item : item.local_path || item.path || item.workspace_path;
      if (typeof path !== "string" || !path.startsWith(destination + "/")) fail("PROVIDER_SHAPE", "Recovery download returned an unexpected destination");
      const measured = await local.digest(path);
      if (expected && measured.sha256 !== expected) fail("BACKUP_DIGEST", "Recovered artifact has different bytes");
      return {saved, path, ...measured};
    }
    async function upload(path, kind, expected) {
      await record({[kind]: {phase: "attempted", file_name: path.split("/").pop(), sha256: expected.sha256, bytes: expected.bytes}});
      const response = await local.upload(path);
      if (!response || !Array.isArray(response.results) || response.results.length !== 1) fail("UPLOAD_UNCERTAIN", "Upload result is incomplete; reconcile before retrying");
      const item = response.results[0];
      if (item.status !== "succeeded" || item.local_metadata_applied !== true) fail("UPLOAD_UNCERTAIN", "Upload or local identity writeback was not fully confirmed; reconcile before retrying");
      if (item.local_path !== undefined && item.local_path !== path) fail("PROVIDER_IDENTITY", "Upload result belongs to another local input");
      const saved = locator(item);
      if (saved.file_name !== path.split("/").pop()) fail("PROVIDER_SHAPE", "Uploaded artifact has an unexpected name");
      await record({[kind]: {phase: "uploaded", locator: saved, sha256: expected.sha256, bytes: expected.bytes}});
      return saved;
    }
    async function preserveBackup() {
      await load();
      let status = await local.status();
      if (!status.source_confirmed) fail("ORDER", "Publish and verify source before transferring its complete backup");
      if (!status.backup_confirmed) {
        const hadIntent = Boolean(status.backup_action);
        // A recovered complete store contains its upload intent but cannot
        // contain its own later acknowledgement. Missing scratch journal data
        // never establishes that either remote write was not attempted.
        const recoveredWithoutJournal = hadIntent && !journal.backup;
        const name = "Continuity-" + plan.batch_id + ".ccbackup";
        let obtained;
        if (journal.backup && journal.backup.locator) {
          const measured = await materialize(journal.backup.locator, journal.backup.sha256);
          obtained = {...measured, saved: journal.backup.locator};
        } else if (journal.backup || hadIntent) {
          obtained = await lookup(name, journal.backup && journal.backup.sha256);
        } else {
          const prepared = await local.prepareBackup(plan);
          const backup = prepared.backup;
          if (!backup || !hash(backup.backup_sha256) || !Number.isSafeInteger(backup.backup_bytes) ||
              backup.backup_bytes < 1 || !backup.target || backup.target.split("/").pop() !== name) fail("BACKUP", "Prepared backup lacks its exact identity");
          const expected = {sha256: backup.backup_sha256, bytes: backup.backup_bytes};
          const measured = await local.digest(backup.target);
          if (canonical(measured) !== canonical(expected)) fail("BACKUP_DIGEST", "Prepared backup bytes changed before upload");
          const saved = await upload(backup.target, "backup", expected);
          obtained = {...await materialize(saved, expected.sha256), saved};
        }
        await local.acceptBackup({transport: "authenticated_library_connector", library_file_id: obtained.saved.library_file_id,
          file_id: obtained.saved.file_id, version: obtained.saved.version, observed_at: now(),
          backup_sha256: obtained.sha256, backup_bytes: obtained.bytes, retrieved_path: obtained.path});
        status = await local.status();
        if (!status.backup_confirmed) fail("BACKUP", "Retrieved backup was not accepted by the local verifier");
        await record({backup: {phase: "confirmed", locator: obtained.saved, sha256: obtained.sha256, bytes: obtained.bytes},
          receipt_may_exist_without_journal: Boolean(journal.receipt_may_exist_without_journal || recoveredWithoutJournal)});
      } else {
        // Historical confirmation does not prove the retained archive is still
        // available. Re-read its exact saved identity and verify its bytes/store
        // before reporting this invocation as a successful recovery check.
        const confirmed = status.backup_action.receipt.result;
        if (!hash(confirmed.backup_sha256) || !Number.isSafeInteger(confirmed.backup_bytes) || confirmed.backup_bytes < 1) {
          fail("BACKUP", "Confirmed backup lacks its exact checksum and size");
        }
        const saved = locator({...confirmed, current_version_number: confirmed.version,
          file_name: "Continuity-" + plan.batch_id + ".ccbackup"});
        const obtained = await materialize(saved, confirmed.backup_sha256);
        if (obtained.bytes !== confirmed.backup_bytes) fail("BACKUP_DIGEST", "Retained backup size differs from its confirmed receipt");
        await local.acceptBackup({transport: "authenticated_library_connector", library_file_id: saved.library_file_id,
          file_id: saved.file_id, version: saved.version, observed_at: now(),
          backup_sha256: obtained.sha256, backup_bytes: obtained.bytes, retrieved_path: obtained.path});
        status = await local.status();
        if (!status.backup_confirmed) fail("BACKUP", "Retained backup was not accepted by the local verifier");
        if (!journal.backup && !journal.receipt) await record({receipt_may_exist_without_journal: true});
      }
      return {backup: status.backup_action.receipt.result, source: status.source_action.receipt.result};
    }
    async function preserveReceipt() {
      await load();
      const status = await local.status();
      if (!status.source_confirmed || !status.backup_confirmed) fail("ORDER", "Both source and retrieved backup must be verified before preserving the receipt");
      if (!journal.backup && !journal.receipt) await record({receipt_may_exist_without_journal: true});
      const value = {format: "continuity-session-receipt", version: 1, plan,
        source: status.source_action.receipt.result, backup: status.backup_action.receipt.result};
      const name = "Continuity-" + plan.batch_id + "-receipt.json";
      const path = local.directory + "/" + name;
      await local.writeJSON(path, value);
      const expected = await local.digest(path);
      let obtained;
      if (journal.receipt && journal.receipt.locator) {
        obtained = {...await materialize(journal.receipt.locator, expected.sha256), saved: journal.receipt.locator};
      } else if (journal.receipt || journal.receipt_may_exist_without_journal) {
        obtained = await lookup(name, expected.sha256);
      } else {
        const saved = await upload(path, "receipt", expected);
        obtained = {...await materialize(saved, expected.sha256), saved};
      }
      if (obtained.bytes !== expected.bytes) fail("RECEIPT_DIGEST", "Retrieved receipt size differs from its verified local content");
      await record({receipt: {phase: "confirmed", locator: obtained.saved, sha256: obtained.sha256, bytes: obtained.bytes}});
      return {locator: obtained.saved, sha256: obtained.sha256, bytes: obtained.bytes};
    }
    async function run() {
      const source = await publishSource();
      const backup = await preserveBackup();
      const receipt = await preserveReceipt();
      const status = await local.status();
      return {batch_id: plan.batch_id, complete: true, batch_complete: true, source, backup, receipt, status,
        current_state_fully_backed_up: status.current_state_fully_backed_up,
        scope: "Verified batch publication, retrieved complete backup and retrieved separate receipt; no main promotion or unattended execution"};
    }
    return {publishSource, preserveBackup, preserveReceipt, run};
  }
  if (typeof module !== "undefined" && module.exports) {
    module.exports = {createSessionBridge, BridgeError, shellQuote: quote, canonical, unwrap, defaultLocal};
  }
  return createSessionBridge;
})();
