const { readFileSync } = require("node:fs");
const { join } = require("node:path");
const vm = require("node:vm");
const assert = require("node:assert/strict");
const { test } = require("node:test");

const source = readFileSync(join(__dirname, "../../src/noyra/web/admin.js"), "utf8");
function functionsBetween(start, end) {
  const from = source.indexOf(start);
  const until = source.indexOf(end, from + start.length);
  assert.ok(from >= 0 && until > from);
  return source.slice(from, until);
}
function context(extra = {}) {
  const nodes = new Map();
  const sandbox = {
    csrfToken: "synthetic-session", overviewLoadVersion: 0, latestDiagnostics: null,
    adminSessionGeneration: 0, adminReadVersions: new Map(), activeLoginAttempt: null,
    projectRecoveryRecords: new Map(), projectRecoveryPending: new Set(),
    $: selector => {
      if (!nodes.has(selector)) nodes.set(selector, { innerHTML: "", textContent: "", value:"", dataset:{},
        options:[], querySelector:()=>null, replaceChildren(){this.innerHTML="";this.textContent="";} });
      return nodes.get(selector);
    },
    esc: value => String(value ?? "").replaceAll("<", "&lt;"),
    formatTimestamp: value => value || "none",
    formatInteger: value => String(value),
    summaryRows: rows => JSON.stringify(rows),
    errorText: error => error.code || error.message,
    lifecycleLabels: { active: "active" }, logStatusLabels: {},
    modelPoolLabels: { economy: "economy", deep: "deep" },
    activityLabel: row => row.summary, activityStatus: row => row.status,
    setStatus: (selector, value) => {
      if (!nodes.has(selector)) nodes.set(selector, { innerHTML: "", textContent: "" });
      nodes.get(selector).textContent = value;
    },
    logout: async () => {}, ...extra,
  };
  const isolated = vm.createContext(sandbox);
  vm.runInContext(functionsBetween("function beginAdminRead(", "let activeSection ="), isolated);
  return { sandbox: isolated, nodes };
}

test("wallet amounts retain exact values across zero and maximum precision", () => {
  const { sandbox } = context({ walletAssetLookup: () => new Map([
    ["eth", { decimals: 18, symbol: "ETH" }],
    ["zero", { decimals: 0, symbol: "Z" }],
    ["max", { decimals: 255, symbol: "M" }],
  ]) });
  vm.runInContext(functionsBetween("function walletAmount(", "function walletObservationLabel("), sandbox);
  assert.equal(sandbox.walletAmount("900719925474099312345", "eth"), "900.719925474099312345 ETH");
  assert.equal(sandbox.walletAmount("0", "eth"), "0 ETH");
  assert.equal(sandbox.walletAmount("42", "zero"), "42 Z");
  assert.equal(sandbox.walletAmount("1", "max"), "0." + "0".repeat(254) + "1 M");
  assert.ok(sandbox.walletAmount("900719925474099312345", "missing").startsWith("900719925474099312345 "));
  assert.ok(!sandbox.walletAmount(9007199254740992, "eth").includes("ETH"));
  assert.ok(!sandbox.walletAmount("1e18", "eth").includes("ETH"));
});

test("a failed task never proves readiness even if its target is now selected", () => {
  const { sandbox, nodes } = context({
    upgradeCheckResult: null, upgradeStatusAvailable: true, upgradeTaskId: null,
    errorText: () => "未通过", upgradeConfirmedTarget: null,
  });
  vm.runInContext(functionsBetween("let upgradeTaskMismatchSince = null;", "async function loadUpgradeCheck("), sandbox);
  const task = { status: "failed", phase: "failed", target_sha: "a".repeat(40) };
  sandbox.renderUpgradeStatus(task, task.target_sha);
  assert.match(nodes.get("#upgrade-status-label").textContent, /历史任务失败/);
  assert.match(nodes.get("#upgrade-status").textContent, /单独核对服务就绪/);
  for (const sha of [null, "b".repeat(40)]) {
    sandbox.renderUpgradeStatus(task, sha);
    assert.equal(nodes.get("#upgrade-status-label").textContent, "升级失败");
  }
});

test("upgrade polling preserves the readiness outcome after refreshing version metadata", async () => {
  const result = { task_id: "task-1", status: "completed", phase: "installed_not_verified" };
  const { sandbox, nodes } = context({
    AbortController, upgradeTaskId: result.task_id, upgradeStatusAvailable: false,
    upgradePollController: null, upgradePollTimer: null,
    upgradeCheckResult: { update_available: false }, request: async () => result,
    loadUpgradeCheck: async () => { nodes.get("#upgrade-status-label").textContent = "已是最新版本"; },
  });
  vm.runInContext(functionsBetween("let upgradeTaskMismatchSince = null;", "async function loadUpgradeCheck("), sandbox);
  await sandbox.pollUpgradeStatus();
  assert.equal(nodes.get("#upgrade-status-label").textContent, "已安装，就绪未验证");
  assert.match(nodes.get("#upgrade-status").textContent, /请核实服务状态/);

  sandbox.renderUpgradeStatus({ ...result, phase: "readiness_verified" });
  assert.equal(nodes.get("#upgrade-status-label").textContent, "升级完成");
  assert.match(nodes.get("#upgrade-status").textContent, /安装与就绪检查已完成/);

  sandbox.renderUpgradeStatus({ ...result, phase: "completed" });
  assert.equal(nodes.get("#upgrade-status").textContent, "升级完成：安装已完成");
});

function modelContext(extra = {}) {
  const { sandbox, nodes } = context({ integerFormatter: { format: String }, ...extra });
  vm.runInContext(functionsBetween("const parameterHelp =", "function addParameterHelp("), sandbox);
  vm.runInContext(functionsBetween("const SQLITE_INT64_MAX =", "function submitButton("), sandbox);
  vm.runInContext(functionsBetween("function readModelLimits(", "async function loadModels("), sandbox);
  return { sandbox, nodes };
}

test("reasoning choices distinguish candidates from endpoint-tested efforts", () => {
  const nodes = new Map();
  const node = (selector) => {
    if (!nodes.has(selector)) nodes.set(selector, {
      value: "", textContent: "", dataset: {}, options: [],
      before() {}, addEventListener() {},
      replaceChildren(...options) { this.options = options; },
    });
    return nodes.get(selector);
  };
  const { sandbox } = context({
    $: node,
    document: { createElement: () => ({ dataset: {}, before() {} }) },
    Option: function Option(label, value) { this.label = label; this.value = value; },
  });
  const code = functionsBetween(
    'const reasoningField = document.createElement("label")',
    "const updateReasoningField =",
  );
  vm.runInContext(`${code}\nthis.applyReasoningProfile = applyReasoningProfile; this.reasoningField = reasoningField; this.updateReasoningCapabilityStatus = updateReasoningCapabilityStatus;`, sandbox);

  sandbox.applyReasoningProfile({
    supported: true,
    efforts: ["low", "medium", "high", "xhigh"],
    tested_efforts: [],
    source: "server_profile",
    status: "unobserved",
  });
  assert.equal(sandbox.reasoningField.hidden, false);
  sandbox.$("#admin-model-reasoning").value = "high";
  sandbox.updateReasoningCapabilityStatus();
  assert.match(sandbox.$("#admin-model-reasoning-status").textContent, /尚未验证/);

  sandbox.applyReasoningProfile({
    supported: true,
    efforts: ["low", "medium", "high", "xhigh"],
    tested_efforts: ["high"],
    source: "probe",
    status: "known",
  });
  assert.equal(sandbox.$("#admin-model-reasoning").value, "high");
  assert.equal(sandbox.$("#admin-model-reasoning-status").textContent, "");
});

function requestContext(extra = {}) {
  const { sandbox, nodes } = context({ upgradeErrorLabels: {}, AbortController, setTimeout, clearTimeout, ...extra });
  vm.runInContext(functionsBetween("const describeRequestError =", "function showSection("), sandbox);
  return { sandbox, nodes };
}

const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
};

for (const oldOutcome of ["success", "failure"]) {
  test(`old login ${oldOutcome} cannot unlock a newer login after logout`, async () => {
    const oldLoad = deferred(), nextSession = deferred();
    const button = { disabled: false };
    let calls = 0;
    const { sandbox } = context({ csrfToken: "", submitButton: () => button,
      stopUpgradePolling: () => {}, stopRuntimeLogPolling: () => {},
      clearChat: () => {}, clearWallet: () => {}, clearPublicPublications: () => {}, document: { querySelectorAll: () => [] },
      renderedModels: new Map(), publicPostActionKeys: new Map(), publicPostLoadVersion: 0,
      modelLoadVersion: 0, usageLoadVersion: 0, usageResourceVersion: 0, healthLoadVersion: 0,
      healthPages: { model: 0, search: 0 },
      request: path => path.endsWith("/logout") ? Promise.resolve({}) :
        ++calls === 1 ? Promise.resolve({ csrf_token: "first" }) : nextSession.promise,
      loadAll: () => oldLoad.promise,
    });
    vm.runInContext(functionsBetween("async function login(", "async function loadOverview("), sandbox);
    sandbox.$("#login-token").value = "synthetic";
    const event = { preventDefault() {}, currentTarget: {} };
    const old = sandbox.login(event);
    await new Promise(setImmediate);
    await sandbox.logout();
    assert.equal(button.disabled, false);
    sandbox.$("#login-token").value = "synthetic-new";
    const fresh = sandbox.login(event);
    await sandbox.login(event); // Double submit cannot create a second session request.
    assert.equal(calls, 2);
    assert.equal(button.disabled, true);
    if (oldOutcome === "failure") oldLoad.reject(new Error("old private error"));
    else oldLoad.resolve();
    await old;
    assert.equal(button.disabled, true);
    assert.ok(!sandbox.$("#login-status").textContent.includes("old private error"));
    sandbox.loadAll = async () => {};
    nextSession.resolve({ csrf_token: "second" });
    await fresh;
    assert.equal(button.disabled, false);
    assert.equal(sandbox.activeLoginAttempt, null);
    assert.equal(sandbox.csrfToken, "second");
  });
}

test("current login error restores submit ownership and allows retry", async () => {
  const button = { disabled: false };
  const { sandbox } = context({ submitButton: () => button,
    request: async () => { throw new Error("current login error"); } });
  vm.runInContext(functionsBetween("async function login(", "async function logout("), sandbox);
  sandbox.$("#login-token").value = "synthetic";
  await sandbox.login({ preventDefault() {}, currentTarget: {} });
  assert.equal(button.disabled, false);
  assert.equal(sandbox.activeLoginAttempt, null);
  assert.equal(sandbox.$("#login-status").textContent, "current login error");
});

test("cost-only protection rejects unknown and zero-priced drafts but allows free or bounded alternatives", () => {
  const { sandbox } = modelContext();
  const payload={limit_enabled:{attempts:false,input_tokens:false,output_tokens:false,cost:true},pricing_status:"unknown",input_usd_per_million:"0.000000",output_usd_per_million:"0.000000"};
  assert.throws(()=>sandbox.validateCostProtection(payload), /成本上限/);
  payload.pricing_status="priced";
  assert.throws(()=>sandbox.validateCostProtection(payload), /成本上限/);
  payload.pricing_status="free";
  assert.doesNotThrow(()=>sandbox.validateCostProtection(payload));
  payload.pricing_status="unknown";payload.limit_enabled.attempts=true;
  assert.doesNotThrow(()=>sandbox.validateCostProtection(payload));
  payload.limit_enabled.attempts=false;payload.input_usd_per_million="0.000001";
  assert.doesNotThrow(()=>sandbox.validateCostProtection(payload));
});

for (const method of ["GET", "POST"]) {
  for (const completion of ["success", "unauthorized", "network", "body"]) {
    test(`${method} request discards ${completion} from a previous session`, async () => {
      let resolve;
      let reject;
      const response = new Promise((yes, no) => { resolve = yes; reject = no; });
      const { sandbox } = requestContext({ fetch: () => response });
      const pending = sandbox.request("/api/admin/fixture", { method });
      if (completion === "body") {
        let bodyResolve;
        const body = new Promise(yes => { bodyResolve = yes; });
        resolve({ ok:true, json:() => body });
        await Promise.resolve();
        sandbox.adminSessionGeneration++;
        sandbox.csrfToken = "another-session";
        bodyResolve({ private_metadata:"old" });
      } else {
        sandbox.adminSessionGeneration++;
        sandbox.csrfToken = "another-session";
        if (completion === "network") reject(new Error("old network error"));
        else resolve({ ok:completion === "success", status:401,
          json:async() => ({ private_metadata:"old", error:"unauthorized" }) });
      }
      await assert.rejects(pending, error => {
        assert.equal(error.staleSession, true);
        assert.equal(error.status, undefined);
        assert.equal(error.code, "admin_session_changed");
        return true;
      });
    });
  }
}

test("current-session request keeps CSRF, normal data and HTTP errors", async () => {
  let headers;
  const { sandbox } = requestContext({ fetch:async(_, options) => {
    headers=options.headers;
    return { ok:true, json:async() => ({ saved:true }) };
  } });
  const result=await sandbox.request("/api/admin/fixture", { method:"POST", body:"{}" });
  assert.equal(result.saved, true);
  assert.equal(headers["X-CSRF-Token"], "synthetic-session");
  sandbox.fetch=async() => ({ok:false,status:401,json:async() => ({error:"unauthorized"})});
  await assert.rejects(sandbox.request("/api/admin/fixture"), error => error.status === 401);
});

test("stale write results cannot reopen a chat or replace current status", async () => {
  let resolve;
  let handler;
  let selected=0;
  const response = new Promise(yes => { resolve=yes; });
  const { sandbox, nodes } = requestContext({
    fetch:() => response, prompt:() => "new chat", selectChat:() => { selected++; },
    loadMailbox:async() => {},
  });
  sandbox.$("#new-conversation").addEventListener=(_, action) => { handler=action; };
  const status=sandbox.$("#message-status"); status.textContent="new-session-status";
  vm.runInContext(functionsBetween('$("#new-conversation").addEventListener', 'for(const [id,action]'), sandbox);
  const pending=handler();
  sandbox.adminSessionGeneration++; sandbox.csrfToken="another-session";
  resolve({ok:true,json:async() => ({conversation_id:"old-private-window",title:"private title"})});
  await pending;
  assert.equal(selected,0);
  assert.equal(nodes.get("#message-status").textContent,"new-session-status");
});

test("each model limit combination ignores disabled values and requires enabled values", () => {
  const { sandbox } = modelContext();
  const fields = { attempts:"daily_attempts", input_tokens:"daily_input_tokens", output_tokens:"daily_output_tokens", cost:"daily_cost_limit_usd" };
  for (const attribute of ["data-draft-limit", "data-limit-dimension"]) {
    for (let mask = 0; mask < 16; mask++) {
      const enabled = Object.fromEntries(Object.keys(fields).map((name, i) => [name, Boolean(mask & (1 << i))]));
      const form = { elements:{}, querySelector:selector => ({ checked:enabled[selector.match(/="([^"]+)"/)[1]] }) };
      for (const [dimension, field] of Object.entries(fields)) form.elements[field] = { value:enabled[dimension] ? "0":"invalid ignored value" };
      const result = sandbox.readModelLimits(form, attribute);
      assert.deepEqual(JSON.parse(JSON.stringify(result.limit_enabled)), enabled);
      for (const [dimension, field] of Object.entries(fields)) {
        assert.equal(field in result, enabled[dimension]);
        if (enabled[dimension]) {
          form.elements[field].value = "";
          assert.throws(() => sandbox.readModelLimits(form, attribute), error => error.budgetField === field);
          form.elements[field].value = "0";
        }
      }
    }
  }
});

test("model remaining allowance is exact and includes reservation only once", () => {
  const { sandbox } = modelContext();
  assert.equal(sandbox.modelBudgetRemaining("100", "35"), "65");
  assert.equal(sandbox.modelBudgetRemaining("10", "35"), "0");
  assert.equal(sandbox.modelBudgetRemaining("9223372036854775807", "1"), "9223372036854775806");
});

test("model deletion warning uses complete pool summary rather than filtered page size", () => {
  const { sandbox } = modelContext();
  const item={pool:"economy",label:"resource",status:"active",key_count:2,available_key_count:1,
    pool_summary:{active_resources:1,available_resources:1}};
  assert.ok(sandbox.modelDeletionMessage(item).includes("最后一个启用资源"));
  item.pool_summary.active_resources=3;
  assert.ok(sandbox.modelDeletionMessage(item).includes("没有其他具有可用密钥"));
  item.pool_summary.available_resources=2;
  assert.ok(!sandbox.modelDeletionMessage(item).includes("可能无法"));
});

function modelDetails() {
  const content={innerHTML:"",insertAdjacentHTML:(_position,html)=>{content.innerHTML+=html;}};
  return { dataset:{id:"resource",loadVersion:"1"}, isConnected:true,
    querySelector:()=>content, content };
}

test("model keys are read on expansion, retry locally and reject stale session responses", async () => {
  let calls=0;
  let resolve;
  const { sandbox }=modelContext({modelLoadVersion:1,renderedModels:new Map([["resource",{group_id:"resource",key_count:1}]]),
    renderModelKey:(_item,key)=>key.key_id,request:async()=>{calls++;if(calls===1)throw new Error("offline");return [{key_id:"metadata"}];}});
  const details=modelDetails();
  await sandbox.loadModelKeys(details);
  assert.ok(details.content.innerHTML.includes("data-model-keys-retry"));
  await sandbox.loadModelKeys(details);
  assert.equal(details.content.innerHTML,"metadata");
  await sandbox.loadModelKeys(details);
  assert.equal(calls,2);
  const stale=modelDetails();
  sandbox.request=()=>new Promise(done=>{resolve=done;});
  const pending=sandbox.loadModelKeys(stale);
  await new Promise(done=>setImmediate(done));
  sandbox.renderedModels.clear();
  resolve([{key_id:"late private metadata"}]);
  await pending;
  assert.ok(!stale.content.innerHTML.includes("late private metadata"));
  assert.equal(stale.dataset.loaded,undefined);
});

test("failed list refresh does not disable key details in the preserved list", async () => {
  const { sandbox }=modelContext({modelLoadVersion:2,renderedModels:new Map([["resource",{group_id:"resource",key_count:1}]]),
    renderModelKey:(_item,key)=>key.key_id,request:async()=>[{key_id:"preserved metadata"}]});
  const details=modelDetails();
  await sandbox.loadModelKeys(details);
  assert.equal(details.content.innerHTML,"preserved metadata");
});

test("expanding many key details bounds concurrent requests and skips detached queued panels", async () => {
  let inFlight=0,max=0;
  const completions=[];
  const { sandbox }=modelContext({modelLoadVersion:1,renderedModels:new Map([["resource",{group_id:"resource",key_count:0}]]),
    request:()=>{max=Math.max(max,++inFlight);return new Promise(resolve=>completions.push(()=>{inFlight--;resolve([]);}));}});
  const panels=Array.from({length:9},()=>modelDetails());
  const pending=panels.map(panel=>sandbox.loadModelKeys(panel));
  await new Promise(done=>setImmediate(done));
  assert.equal(completions.length,4);
  for(const panel of panels.slice(4))panel.isConnected=false;
  for(const complete of completions)complete();
  await Promise.all(pending);
  assert.equal(max,4);
  assert.equal(completions.length,4);
});

test("declining draft connection test never invokes the provider endpoint", async () => {
  let handler,writes=0;
  const { sandbox }=context({$:()=>({addEventListener:(_event,callback)=>{handler=callback;}}),
    window:{confirm:()=>false},request:async()=>{writes++;}});
  vm.runInContext(functionsBetween('$("#admin-model-test").addEventListener', '$("#admin-model-discover").addEventListener'), sandbox);
  const button={disabled:false};
  await handler({currentTarget:button});
  assert.equal(writes,0);
  assert.equal(button.disabled,false);
});

test("wallet freshness uses the effective server observation threshold", () => {
  const { sandbox } = context({ walletObservationHealth: {
    evaluated_at: "2026-10-10T00:01:00Z", stale_after_seconds: 60,
  } });
  vm.runInContext(functionsBetween("function walletObservationLabel(", "function walletRPCHost("), sandbox);
  const fresh = sandbox.walletObservationLabel("2026-10-10T00:00:55Z");
  const expired = sandbox.walletObservationLabel("2026-10-09T23:59:55Z");
  assert.notEqual(fresh, expired);
  sandbox.walletObservationHealth.stale_after_seconds = 120;
  assert.equal(sandbox.walletObservationLabel("2026-10-09T23:59:55Z"), fresh);
  assert.notEqual(sandbox.walletObservationLabel("2026-10-10T00:02:00Z"), fresh);
});

test("wallet pages navigate stable cursors and reset when the filter changes", async () => {
  const paths=[];
  const { sandbox } = context({URLSearchParams, walletListPages:new Map(), walletListVersions:new Map(), walletListEpoch:0,
    request:async path=>{paths.push(path);return {items:[{id:paths.length}],total:52,has_more:true,next_cursor:"synthetic-next"};},
  });
  vm.runInContext(functionsBetween("async function readWalletPage(", "async function loadWalletRegistry("),sandbox);
  await sandbox.readWalletPage("acquisitions",{status:"queued"});
  await sandbox.readWalletPage("acquisitions",{status:"queued",move:"next"});
  assert.ok(paths[1].includes("cursor=synthetic-next"));
  assert.equal(sandbox.walletListPages.get("acquisitions").items.length,1);
  await sandbox.readWalletPage("acquisitions",{status:"queued",move:"previous"});
  assert.ok(!paths[2].includes("cursor="));
  await sandbox.readWalletPage("acquisitions",{status:"unknown",move:"next"});
  assert.ok(!paths[3].includes("cursor="));
  assert.equal(sandbox.walletListPages.get("acquisitions").index,0);
});

test("wallet page responses cannot repopulate a cleared session", async () => {
  let resolve;
  const { sandbox } = context({URLSearchParams, walletListPages:new Map(), walletListVersions:new Map(), walletListEpoch:0,
    request:()=>new Promise(done=>{resolve=done;}),
  });
  vm.runInContext(functionsBetween("async function readWalletPage(", "async function loadWalletRegistry("),sandbox);
  const pending=sandbox.readWalletPage("orders");
  sandbox.walletListEpoch++;
  sandbox.walletListVersions.clear();
  resolve({items:[{id:"private"}],total:1,has_more:false,next_cursor:null});
  assert.equal(await pending,null);
  assert.equal(sandbox.walletListPages.size,0);
});

test("wallet order controls recheck the selected page and require a confirmation", async () => {
  const code=functionsBetween('$("#wallet-order-list").addEventListener("click"', '$("#admin-model-form").addEventListener');
  for(const action of ["execute","confirm","reject","cancel"]){
    const calls=[];
    let handler;
    const {sandbox}=context({walletOrders:[{order_id:"o",status:action==="execute"||action==="cancel" ? "reserved":"awaiting_confirmation",amount:"10",asset_id:"a",network_id:"n",recipient_address:"recipient"}],
      $:()=>({addEventListener:(_event,fn)=>{handler=fn;}}),loadWalletEconomy:async options=>{calls.push(options);},
      request:async path=>{calls.push(path);},walletRefreshAfterWrite:async()=>{},
      walletAmount:()=>"10 ETH",confirm:()=>false,prompt:()=>"test reason",setStatus:()=>{},
    });
    vm.runInContext(code,sandbox);
    const button={dataset:{walletOrderAction:action,orderId:"o"},disabled:false};
    await handler({target:{closest:()=>button}});
    assert.equal(calls.length,1);
    assert.equal(calls[0].move,"current");
    assert.equal(button.disabled,false);
  }
});

test("wallet order controls reject changed state and submit only the confirmed action", async () => {
  const code=functionsBetween('$("#wallet-order-list").addEventListener("click"', '$("#admin-model-form").addEventListener');
  for(const action of ["execute","confirm","reject","cancel"]){
    for(const changed of [true,false]){
      const writes=[];
      let handler;
      const {sandbox}=context({walletOrders:[],
        $:()=>({addEventListener:(_event,fn)=>{handler=fn;}}),
        loadWalletEconomy:async()=>{sandbox.walletOrders=[{order_id:"o",status:changed ? "confirmed":(["execute","cancel"].includes(action) ? "reserved":"awaiting_confirmation"),amount:"10",asset_id:"a",network_id:"n",recipient_address:"recipient"}];},
        request:async(path,options)=>{writes.push({path,options});},walletRefreshAfterWrite:async()=>{},
        walletAmount:()=>"10 ETH",confirm:()=>true,prompt:()=>"test reason",setStatus:()=>{},
      });
      vm.runInContext(code,sandbox);
      await handler({target:{closest:()=>({dataset:{walletOrderAction:action,orderId:"o"}})}});
      assert.equal(writes.length,changed ? 0:1);
      if(!changed){
        assert.equal(writes[0].path,`/api/admin/wallet-orders/o/${action}`);
        assert.equal(writes[0].options.method,"POST");
        assert.deepEqual(JSON.parse(writes[0].options.body),["reject","cancel"].includes(action) ? {reason:"test reason"}:{});
      }
    }
  }
});

test("overview reads only summary sources and preserves partial failure visibility", async () => {
  const paths = [];
  const { sandbox, nodes } = context({ request: async path => {
    paths.push(path);
    if (path === "/api/state") return { lifecycle: { state: "active" }, online: true };
    if (path === "/api/admin/lifecycle-summary") throw new Error("synthetic-unavailable");
    if (path.startsWith("/api/admin/activity-logs")) return { items: [] };
    return { cognition: { enabled: true, pending_interactions: [], waiting_interaction_tasks: [] },
      integrity: { status: "ok" }, operator_health: { archive_key: { configured: false } },
      wallet_execution: { configured: false }, unknown: { model_calls: 0 } };
  } });
  vm.runInContext(functionsBetween("async function loadOverview()", "function renderModelObservability("), sandbox);
  const failures = await sandbox.loadOverview();
  assert.equal(failures.length, 1);
  assert.equal(paths.length, 4);
  assert.ok(paths.every(path => !path.includes("upgrade") && !path.includes("wallet-") && !path.includes("model-resources") && path !== "/api/diagnostics"));
  assert.ok(paths.includes("/api/admin/runtime-summary"));
  assert.ok(nodes.get("#overview-attention").innerHTML.includes('data-priority="risk"'));
  assert.ok(!nodes.get("#overview-attention").innerHTML.includes('data-priority="blocker"'));
});

test("overview sorts blocking findings before risk and reminders and escapes text", () => {
  const { sandbox, nodes } = context();
  vm.runInContext(functionsBetween("async function loadOverview()", "function renderModelObservability("), sandbox);
  sandbox.renderOverviewAttention({ cognition: { enabled: true, pending_interactions: [{}] },
    storage: { cognition_allowed: false }, unknown: { model_calls: 1 } },
  [{ label: "<script>", error: new Error("<unsafe>") }]);
  const html = nodes.get("#overview-attention").innerHTML;
  assert.ok(html.indexOf('data-priority="blocker"') < html.indexOf('data-priority="risk"'));
  assert.ok(html.indexOf('data-priority="risk"') < html.indexOf('data-priority="reminder"'));
  assert.ok(!html.includes("<script>"));
});

test("overview does not treat missing cognition or optional encryption as blockers", () => {
  const { sandbox, nodes } = context();
  vm.runInContext(functionsBetween("async function loadOverview()", "function renderModelObservability("), sandbox);
  sandbox.renderOverviewAttention({operator_health:{at_rest:{ready:false,enforced:false}}});
  assert.ok(!nodes.get("#overview-attention").innerHTML.includes('data-priority="blocker"'));
  sandbox.renderOverviewAttention({cognition:{enabled:false}});
  assert.ok(nodes.get("#overview-attention").innerHTML.includes('data-priority="blocker"'));
});

test("overview retains previously loaded events and lifecycle when their reads fail", async () => {
  const { sandbox, nodes } = context({request:async()=>{throw new Error("offline");}});
  sandbox.$("#overview-events").innerHTML="older events";
  sandbox.$("#overview-lifecycle").innerHTML="older lifecycle";
  vm.runInContext(functionsBetween("async function loadOverview()", "function renderModelObservability("), sandbox);
  await sandbox.loadOverview();
  assert.equal(nodes.get("#overview-events").innerHTML,"older events");
  assert.equal(nodes.get("#overview-lifecycle").innerHTML,"older lifecycle");
  assert.ok(nodes.get("#overview-updated").textContent.includes("·"));
});

test("failed version checks display the server error without losing the installed version", async () => {
  const { sandbox, nodes } = context({ upgradeCheckResult: {},
    request: async () => { throw { status: 503, code: "upgrade_no_stable_release" }; },
    setStatus: (selector, value) => { sandbox.$(selector).textContent = value; },
  });
  sandbox.$("#upgrade-current-version").textContent = "installed-synthetic";
  vm.runInContext(functionsBetween("async function loadUpgradeCheck(", "async function loadUpgradePanel("), sandbox);
  assert.equal(await sandbox.loadUpgradeCheck(), null);
  assert.equal(nodes.get("#upgrade-current-version").textContent, "installed-synthetic");
  assert.equal(nodes.get("#upgrade-commit-title").textContent, "upgrade_no_stable_release");
});

test("chat logout clears local drafts without invoking a retired erasure control", () => {
  const chat={current:{conversation_id:"c"},windows:[{}],rows:[{}],drafts:new Map([["c","draft"]]),
    keys:new Map([["c","key"]]),generation:1,listGeneration:2,timer:42};
  const {sandbox,nodes}=context({chat,clearQQIdentity:()=>{},clearTimeout:()=>{}});
  for(const id of ["#mailbox-list","#conversation-list"]) sandbox.$(id).replaceChildren=()=>{};
  vm.runInContext(functionsBetween("function clearChat()", "async function loadMailbox("),sandbox);
  sandbox.clearChat();
  assert.equal(chat.current,null);
  assert.equal(chat.drafts.size,0);
  assert.equal(chat.keys.size,0);
  assert.equal(chat.generation,2);
  assert.equal(chat.listGeneration,3);
  assert.equal(nodes.get("#admin-message").value,"");
  assert.ok(!source.includes("erasure-assessment"));
  const html=readFileSync(join(__dirname,"../../src/noyra/web/admin.html"),"utf8");
  assert.ok(!html.includes("assess-conversation-erasure"));
  assert.ok(!html.includes("conversation-erasure-assessment"));
});

const readModules = [
  ["loadSearchProviders", "async function loadSearchProviders(", "async function loadCapabilities(", [[],{mode:"auto"}]],
  ["loadCapabilities", "async function loadCapabilities(", "async function loadChannels(", [[]]],
  ["loadMigration", "async function loadMigration(", "function summaryRows(", [{allowed_target_ids:[],allowed_regions:[]},[],[],[]]],
  ["loadChannels", "async function loadChannels(", "let qqIdentity =", [[],[]]],
  ["loadRuntime", "async function loadRuntime(", "async function loadAll(", [{cognition:{}},{usage:{}}]],
  ["loadSetupGuide", "async function loadSetupGuide(", "const chat =", [[],[],[],{}]],
  ["loadRetention", "async function loadRetention(", "async function runRetention(", [{}]],
];
test("runtime diagnostics distinguish configured embedding from the provider currently in use", async () => {
  const { sandbox, nodes } = context({
    request: path => Promise.resolve(path === "/api/diagnostics"
      ? { cognition: { enabled: true, embedding_runtime: { status: "restart_required" } } }
      : { usage: {} }),
  });
  vm.runInContext(functionsBetween("async function loadRuntime(", "async function loadAll("), sandbox);
  await sandbox.loadRuntime();
  assert.match(nodes.get("#runtime-summary").innerHTML, /已配置，重启后生效/);
  assert.match(nodes.get("#runtime-summary").innerHTML, /向量资源/);
});

for (const [name,start,end,payloads] of readModules) {
  test(`${name} discards old session responses even after a new login`,async()=>{
    const waiting=[];
    let renders=0;
    const {sandbox,nodes}=context({channelBindings:[],renderSetupGuide:()=>renders++,renderRetention:()=>renders++,
      request:()=>new Promise(resolve=>waiting.push(resolve))});
    vm.runInContext(functionsBetween(start,end),sandbox);
    const pending=sandbox[name]();
    sandbox.adminSessionGeneration++;
    sandbox.csrfToken="another-session";
    waiting.forEach((resolve,i)=>resolve(payloads[i]));
    await pending;
    assert.equal(renders,0);
    assert.equal(nodes.size,0);
    assert.equal(sandbox.channelBindings.length,0);
  });
  test(`${name} preserves latest refresh when an older response finishes last`,async()=>{
    const waiting=[];
    const {sandbox,nodes}=context({channelBindings:[],renderSetupGuide:()=>{},renderRetention:()=>{},
      request:()=>new Promise(resolve=>waiting.push(resolve))});
    vm.runInContext(functionsBetween(start,end),sandbox);
    const first=sandbox[name]();
    const count=waiting.length;
    const second=sandbox[name]();
    waiting.slice(count).forEach((resolve,i)=>resolve(payloads[i]));
    await second;
    const snapshot=JSON.stringify([...nodes]);
    waiting.slice(0,count).forEach((resolve,i)=>resolve(payloads[i]));
    await first;
    assert.equal(JSON.stringify([...nodes]),snapshot);
  });
}

test("stale private read errors do not become new-session errors",async()=>{
  let reject;
  const {sandbox}=context({request:()=>new Promise((_resolve,no)=>reject=no)});
  vm.runInContext(functionsBetween("async function loadCapabilities(","async function loadChannels("),sandbox);
  const pending=sandbox.loadCapabilities();
  sandbox.adminSessionGeneration++;
  reject({status:401,code:"unauthorized"});
  await pending;
});

test("logout clears every private panel, loaded option, cache and open dialog",async()=>{
  let closed=0;
  const form={dataset:{dirty:"1",revision:"7",lengthRevision:"9"},reset(){}};
  const secret={value:"synthetic secret"};
  const {sandbox,nodes}=context({request:async()=>null,stopUpgradePolling:()=>{},stopRuntimeLogPolling:()=>{},
    clearChat:()=>{},clearWallet:()=>{}, clearPublicPublications:()=>{},document:{querySelectorAll:selector=>{
      if(selector==="#admin-shell form")return [form];
      if(selector.includes("input[type=password]"))return [secret];
      if(selector==="dialog[open]")return [{close:()=>closed++}];
      return [];
    }},renderedModels:new Map([["private",{}]]),publicPostActionKeys:new Map(),
    publicPostLoadVersion:0,modelLoadVersion:0,usageLoadVersion:0,usageResourceVersion:0,
    healthLoadVersion:0,healthPages:{model:50,search:50}});
  vm.runInContext(functionsBetween("async function logout(","async function loadOverview("),sandbox);
  for(const id of ["search-provider-list","capability-list","channel-list","binding-list",
    "migration-policy-summary","migration-target-list","migration-proposal-list","migration-task-list",
    "runtime-summary","project-recovery-list","public-post-usage","setup-guide-list","model-observability-summary","retention-summary"])
    sandbox.$("#"+id).innerHTML="private data";
  await sandbox.logout();
  assert.equal(sandbox.csrfToken,"");
  assert.equal(secret.value,"");
  assert.deepEqual(form.dataset,{});
  assert.equal(sandbox.renderedModels.size,0);
  assert.equal(sandbox.channelBindings.length,0);
  assert.equal(closed,1);
  assert.ok([...nodes.values()].every(node=>!node.innerHTML.includes("private data")));
});

for (const stale of [false,true]) for (const failed of [false,true]) {
  test(`write refresh isolates session: stale=${stale}, failed=${failed}`,async()=>{
    let finish,reject;
    const waiting=new Promise((yes,no)=>{finish=yes;reject=no;});
    const {sandbox}=context();
    vm.runInContext(functionsBetween("async function walletRefreshAfterWrite(","function walletNetworkLookup("),sandbox);
    const pending=sandbox.walletRefreshAfterWrite("#status","saved",()=>waiting);
    if(stale){sandbox.adminSessionGeneration++;sandbox.csrfToken="new-session";sandbox.$("#status").textContent="new-session";}
    if(failed) reject(stale ? {staleSession:true} : {code:"read_failed"}); else finish();
    await pending;
    assert.equal(sandbox.$("#status").textContent,stale ? "new-session" : failed ? "saved；读取更新失败，请刷新核对。read_failed" : "saved");
  });
}

for (const module of ["chat","retention"]) for (const failed of [false,true]) {
  test(`${module} write continuation and buttons ignore old session (${failed ? "failure" : "success"})`,async()=>{
    let handler,finish,reject,entered;
    const reading=new Promise(yes=>entered=yes);
    const refresh=()=>{entered();return new Promise((yes,no)=>{finish=yes;reject=no;});};
    const button={disabled:false};
    const form={dataset:{revision:"1",dirty:"1"},querySelectorAll:()=>[]};
    const {sandbox}=context({submitButton:()=>button,request:async()=>({}),loadRetention:refresh,loadChatMessages:refresh,
      chat:{current:{status:"active",conversation_id:"one"},keys:new Map(),drafts:new Map()},crypto:{randomUUID:()=>"key"}});
    const selector=module==="chat" ? "#admin-message-form" : "#retention-settings-form";
    sandbox.$(selector).addEventListener=(_kind,callback)=>handler=callback;
    sandbox.$("#admin-message").value="hello";
    vm.runInContext(module==="chat" ? functionsBetween('$("#admin-message-form").addEventListener', '$("#wallet-enqueue-asset")') : functionsBetween('$("#retention-settings-form").addEventListener("submit"','let usageLoadVersion ='),sandbox);
    const pending=handler({preventDefault(){},currentTarget:form});
    await reading;
    sandbox.adminSessionGeneration++;sandbox.csrfToken="new-session";
    const status=module==="chat" ? "#message-status" : "#retention-status";
    sandbox.$(status).textContent="new-session";button.disabled=true;
    if(failed)reject({staleSession:true});else finish();
    await pending;
    assert.equal(sandbox.$(status).textContent,"new-session");
    assert.equal(button.disabled,true);
  });
}

test("dirty migration refresh retains its editing revision and all draft values",async()=>{
  let revision=1;
  const {sandbox}=context({request:async path=>path.endsWith("policy") ? {revision,max_cost_microusd:100,allowed_target_ids:[],allowed_regions:[]} : []});
  const form=sandbox.$("#migration-policy-form");
  const cost=sandbox.$("#migration-max-cost");form.elements=[cost];
  vm.runInContext(functionsBetween("async function loadMigration(","function summaryRows("),sandbox);
  await sandbox.loadMigration();assert.equal(form.dataset.revision,"1");
  form.dataset.dirty="1";cost.value="7";revision=2;
  await sandbox.loadMigration();assert.equal(form.dataset.revision,"1");assert.equal(cost.value,"7");
  delete form.dataset.dirty;
  await sandbox.loadMigration();assert.equal(form.dataset.revision,"2");assert.equal(cost.value,100);
});

function migrationSubmitContext(request,confirm=()=>true) {
  let handler;
  const {sandbox}=context({request,window:{confirm},loadMigration:async()=>{}});
  const form=sandbox.$("#migration-policy-form");form.elements=[];form.dataset={revision:"1",dirty:"1"};
  form.addEventListener=(_kind,callback)=>handler=callback;
  for(const [name,value] of Object.entries({"approval-mode":"disabled","wallet-mode":"external_signer_rebind","cooldown":"7","max-cost":"0","min-free":"0","trust":"3","downtime":"3600"}))sandbox.$("#migration-"+name).value=value;
  vm.runInContext(functionsBetween('$("#migration-policy-form").addEventListener("submit"','$("#admin-message-form")'),sandbox);
  return {sandbox,form,submit:()=>handler({preventDefault(){},currentTarget:form})};
}

test("migration old draft cannot submit with another writer's latest revision",async()=>{
  const writes=[];
  const {sandbox,form,submit}=migrationSubmitContext(async(_path,options)=>{if(options)writes.push(JSON.parse(options.body));return {revision:2};});
  await submit();assert.equal(writes.length,0);assert.equal(form.dataset.dirty,"1");assert.equal(form.dataset.revision,"1");
  assert.match(sandbox.$("#migration-status").textContent,/草稿已保留/);
});

test("migration captures draft before GET and preserves final backend CAS conflict",async()=>{
  let finish,saved;
  const {sandbox,form,submit}=migrationSubmitContext((_path,options)=>{
    if(!options)return new Promise(yes=>finish=yes);
    saved=JSON.parse(options.body);return Promise.reject({status:409});
  });
  const control={disabled:false};form.elements=[control];
  const pending=submit();assert.equal(control.disabled,true);
  sandbox.$("#migration-max-cost").value="100";
  finish({revision:1});await pending;
  assert.equal(saved.expected_revision,1);assert.equal(saved.max_cost_microusd,0);
  assert.equal(form.dataset.dirty,"1");assert.equal(control.disabled,false);
  assert.match(sandbox.$("#migration-status").textContent,/版本冲突/);
});

test("migration risk confirmation still blocks entering automatic mode",async()=>{
  let writes=0,confirmations=0;
  const {sandbox,form,submit}=migrationSubmitContext(async(_path,options)=>{if(options)writes++;return {revision:1,approval_mode:"disabled"};},()=>{confirmations++;return false;});
  sandbox.$("#migration-approval-mode").value="policy_auto";
  await submit();assert.equal(writes,0);assert.equal(confirmations,1);assert.equal(form.dataset.dirty,"1");
});


function observationContext(extra = {}) {
  const result = context(extra);
  vm.runInContext(functionsBetween("function formatMicroUsd(", "function budgetError("), result.sandbox);
  vm.runInContext(functionsBetween("async function loadOverview()", "function renderModelObservability("), result.sandbox);
  return result;
}

for (const [reason, text] of [
  ["recent_success", "近期循环成功"], ["paused", "主体已暂停"],
  ["resting", "休息"], ["stopped", "已停止"],
  ["cooling_down", "冷却"], ["recovering", "恢复"],
  ["tick_not_recent", "不是故障定论"], ["insufficient_evidence", "不能据此显示正常"],
]) {
  test(`runtime explanation distinguishes ${reason} without inventing a per-message failure`, () => {
    const { sandbox } = observationContext();
    const explanation = sandbox.runtimeExplanation({database_observation:"ok",loop:{reason_code:reason}});
    assert.ok(explanation.join(" ").includes(text));
    assert.ok(!explanation.join(" ").includes("必须回复"));
  });
}

test("autonomy progress explanation keeps planned sleep distinct from blockers", () => {
  const { sandbox } = observationContext();
  for (const [reason, text] of [
    ["planned_sleep", "正常生命周期"],
    ["budget_wait", "预算耗尽后的计划休息"],
    ["storage_pressure", "存储压力阻止"],
    ["evidence_capacity", "必要证据容量"],
    ["safety_quarantine", "完整性安全隔离"],
    ["manual_pause", "人工暂停"],
    ["tick_stalled", "没有确认的循环进展"],
    ["sleep_evidence_unavailable", "缺少匹配的休眠记录"],
  ]) {
    const explanation = sandbox.runtimeExplanation({
      database_observation: "ok",
      autonomy: { reason_code: reason },
      loop: { reason_code: "recent_success" },
    });
    assert.ok(explanation.join(" ").includes(text), reason);
  }
});

test("transient storage blockers explain their automatic recheck without implying capacity auto-clears", () => {
  const { sandbox } = observationContext();
  const pressure = sandbox.runtimeExplanation({
    database_observation:"ok",
    autonomy:{reason_code:"storage_pressure",next_recheck_interval_seconds:60},
    loop:{reason_code:"recent_success"},
  });
  assert.ok(pressure.join(" ").includes("自动重检间隔约 60 秒"));

  const encrypted = sandbox.runtimeExplanation({
    database_observation:"ok",
    autonomy:{reason_code:"at_rest_boundary_unavailable",next_recheck_interval_seconds:30},
    loop:{reason_code:"recent_success"},
  });
  assert.ok(encrypted.join(" ").includes("加密数据卷暂未就绪"));
  assert.ok(encrypted.join(" ").includes("自动重检间隔约 30 秒"));

  const capacity = sandbox.runtimeExplanation({
    database_observation:"ok",
    autonomy:{reason_code:"evidence_capacity",next_recheck_interval_seconds:60},
    loop:{reason_code:"recent_success"},
  });
  assert.ok(capacity.join(" ").includes("需要人工处理"));
  assert.ok(capacity.join(" ").includes("不会自动清理"));
  assert.ok(!capacity.join(" ").includes("自动重检间隔"));
});

test("encrypted-storage denial replaces stale observations and the next healthy read clears it", async () => {
  let degraded = true;
  const { sandbox, nodes } = observationContext({request: async (path) => {
    if (degraded) {
      throw Object.assign(new Error("at_rest_boundary_unavailable"), {
        status: 503, code: "at_rest_boundary_unavailable",
      });
    }
    if (path === "/api/admin/runtime-summary") return {
      format: "noyra-runtime-observation/v1", database_observation: "ok",
      cognition: {enabled:true}, autonomy: {status:"running",reason_code:"running",blockers:[]},
      attention: {},
    };
    throw Object.assign(new Error("Other reads unavailable"), {status:503});
  }});
  sandbox.$("#overview-observation").innerHTML = "Healthy fixture";
  await sandbox.loadOverview();
  const message = nodes.get("#overview-observation").innerHTML;
  assert.match(message, /加密存储未就绪/);
  assert.match(message, /重检间隔暂不可读取/);
  assert.doesNotMatch(message, /Healthy fixture|自动重检间隔约/);
  assert.equal(nodes.get("#overview-attention").innerHTML.match(/data-priority="blocker"/g)?.length, 1);
  degraded = false;
  await sandbox.loadOverview();
  assert.match(nodes.get("#overview-observation").innerHTML, /自主循环近期有完成记录/);
  assert.doesNotMatch(nodes.get("#overview-attention").innerHTML, /加密存储|重检间隔/);
});

test("planned sleep stays informational while concrete autonomy blockers alert", () => {
  const { sandbox, nodes } = observationContext();
  sandbox.renderOverviewAttention({
    format: "noyra-runtime-observation/v1",
    database_observation: "ok",
    cognition: { enabled: true },
    loop: { reason_code: "resting" },
    autonomy: { status: "planned_sleep", reason_code: "planned_sleep", blockers: [] },
    attention: {},
  });
  assert.doesNotMatch(nodes.get("#overview-attention").innerHTML, /data-priority="blocker"|data-priority="risk"/);

  sandbox.renderOverviewAttention({
    format: "noyra-runtime-observation/v1",
    database_observation: "ok",
    cognition: { enabled: true },
    loop: { reason_code: "resting" },
    autonomy: {
      status: "planned_sleep",
      reason_code: "planned_sleep",
      blockers: ["evidence_capacity"],
    },
    attention: {},
  });
  assert.match(nodes.get("#overview-attention").innerHTML, /必要证据容量已达上限/);
  assert.match(nodes.get("#overview-attention").innerHTML, /data-priority="blocker"/);
});

test("missing sleep evidence is surfaced as uncertain autonomy progress", () => {
  const { sandbox, nodes } = observationContext();
  sandbox.renderOverviewAttention({
    format: "noyra-runtime-observation/v1",
    database_observation: "ok",
    cognition: { enabled: true },
    autonomy: {
      status: "unknown",
      reason_code: "sleep_evidence_unavailable",
      blockers: [],
    },
    attention: {},
  });
  assert.match(nodes.get("#overview-attention").innerHTML, /缺少匹配的休眠记录/);
  assert.match(nodes.get("#overview-attention").innerHTML, /data-priority="risk"/);
});
test("runtime overview uses bounded sample money exactly and explains missing evidence", () => {
  const { sandbox, nodes } = observationContext();
  sandbox.renderRuntimeObservation({format:"noyra-runtime-observation/v1",database_observation:"ok",
    cognition:{enabled:true},lifecycle:"active",autonomy:{status:"running",reason_code:"running",blockers:[]},loop:{reason_code:"recent_success",consecutive_failures:0},
    resources:{rss_bytes:1048576,data_free_bytes:null,database_bytes:4096,wal_bytes:0},
    model_sample:{call_limit:100,calls:100,attempts:500,calls_truncated:true,attempts_truncated:true,
      succeeded_calls:98,failed_calls:1,unknown_calls:1,known_cost_microusd:"9007199254740993",
      missing_cost_attempts:2,estimated_calls:1,call_elapsed_ms_p50:20,call_elapsed_ms_p95:300,
      call_elapsed_samples:99}}, {lifecycle:{state:"active"}});
  const summary=nodes.get("#cognition-summary").innerHTML;
  assert.ok(summary.includes("9007199254.740993"));
  assert.ok(summary.includes("不是今日总量") && summary.includes("非供应商账单"));
  assert.ok(summary.includes("截断") && summary.includes("含排队与重试"));
  assert.ok(nodes.get("#storage-summary").innerHTML.includes("未读取"));
  assert.ok(nodes.get("#overview-metrics").innerHTML.includes("自主运行"));
  assert.ok(nodes.get("#cognition-state").textContent.includes("连通性未由摘要验证"));
});

test("embedding-only exhaustion shows a risk, not a cognition blocker", () => {
  const { sandbox, nodes } = observationContext();
  sandbox.renderOverviewAttention({
    format: "noyra-runtime-observation/v1",
    database_observation: "ok",
    cognition: { enabled: true },
    autonomy: {
      status: "running", reason_code: "running", blockers: [],
      evidence_capacity: { blocks_embedding: true, blocks_cognition: false },
    },
    attention: {},
  });
  const html = nodes.get("#overview-attention").innerHTML;
  assert.match(html, /向量证据容量已达上限/);
  assert.match(html, /data-priority="risk"/);
  assert.doesNotMatch(html, /data-priority="blocker"/);
});

test("core capacity warnings show headroom without reporting a blocker", () => {
  const { sandbox, nodes } = observationContext();
  const capacity = {
    available: true, core_warning_threshold_percent: 80,
    core_near_limit: [{table:"model_calls", count:80, limit:100, remaining:20}],
  };
  const data = {
    format: "noyra-runtime-observation/v1", database_observation: "ok",
    cognition: {enabled:true}, attention: {},
    autonomy: {status:"running", reason_code:"running", blockers:[], evidence_capacity:capacity},
  };
  sandbox.renderOverviewAttention(data);
  const html = nodes.get("#overview-attention").innerHTML;
  assert.match(html, /data-priority="risk"/);
  assert.match(html, /80% 预警线：model_calls 剩余 20 行/);
  assert.match(html, /data-setup-go="retention"/);
  assert.doesNotMatch(html, /data-priority="blocker"/);

  const details = sandbox.$("#overview-retention");
  let focused = false;
  details.open = false;
  details.querySelector = (selector) => {
    assert.equal(selector, "summary");
    return {focus: () => { focused = true; }};
  };
  sandbox.handleOverviewNavigation({target:{closest:()=>({dataset:{setupGo:"retention"}})}});
  assert.equal(details.open, true);
  assert.equal(focused, true);

  capacity.available = false;
  sandbox.renderOverviewAttention(data);
  assert.doesNotMatch(nodes.get("#overview-attention").innerHTML, /容量接近上限/);
});

test("runtime overview unavailable is not zero cost, current health or a reason to reset data", () => {
  const { sandbox, nodes } = observationContext();
  sandbox.renderRuntimeObservation({database_observation:"unavailable",resources:{},cognition:{}},null);
  assert.ok(nodes.get("#overview-observation").innerHTML.includes("不自动重置"));
  assert.ok(nodes.get("#cognition-summary").innerHTML.includes("不按零处理"));
  assert.ok(nodes.get("#overview-metrics").innerHTML.includes("未读取"));
  sandbox.renderOverviewAttention({format:"noyra-runtime-observation/v1",database_observation:"unavailable",cognition:{enabled:true}});
  assert.ok(nodes.get("#overview-attention").innerHTML.includes('data-priority="risk"'));
});

test("late lightweight observation cannot repopulate a logged-out overview", async () => {
  const pending=deferred();
  const { sandbox, nodes } = observationContext({request:()=>pending.promise});
  const load=sandbox.loadOverview();
  sandbox.overviewLoadVersion++;sandbox.csrfToken="";
  pending.resolve({format:"noyra-runtime-observation/v1",database_observation:"ok"});
  await load;
  assert.ok(!nodes.has("#overview-observation"));
});

test("runtime explanation ignores injected reason labels and safe resource formatting rejects invalid values", () => {
  const { sandbox, nodes } = observationContext();
  sandbox.renderRuntimeObservation({database_observation:"ok",loop:{reason_code:'<img src=x onerror=alert(1)>'},resources:{},cognition:{}},null);
  assert.ok(!nodes.get("#overview-observation").innerHTML.includes("<img"));
  for(const value of [null,undefined,-1,Infinity,"1024",9007199254740992])assert.equal(sandbox.observationBytes(value),"未读取");
});


test("setup guide never mistakes a lightweight observation or absent diagnostics for payment readiness", () => {
  const { sandbox, nodes }=context();
  vm.runInContext(functionsBetween("function renderSetupGuide(", "async function loadSetupGuide("),sandbox);
  const ready=value=>({status:"fulfilled",value});
  const rows=[ready([{status:"active"}]),ready([]),ready([]),ready({mode:"automatic",per_order_limit:"10",daily_limit:"100"})];
  sandbox.renderSetupGuide(rows);
  assert.ok(nodes.get("#setup-guide-list").innerHTML.includes("无法确认钱包配置"));
  sandbox.renderSetupGuide([...rows,ready({wallet_execution:{configured:true}})]);
  const html=nodes.get("#setup-guide-list").innerHTML;
  assert.ok(html.includes("配置齐备（未实测）") && html.includes("实际准入未由向导验证"));
  assert.ok(!html.includes("签名器可用"));
  sandbox.renderSetupGuide([...rows,ready({wallet_execution:{configured:false}})]);
  assert.ok(!nodes.get("#setup-guide-list").innerHTML.includes("付款保持关闭"));
});

test("lightweight overview retains capped warnings about historical unknown payments", () => {
  const { sandbox,nodes }=observationContext();
  sandbox.renderOverviewAttention({format:"noyra-runtime-observation/v1",database_observation:"ok",
    cognition:{enabled:true},loop:{reason_code:"recent_success"},
    model_sample:{unknown_calls:0},attention:{unknown_payments:{count:50,more:true}}});
  const html=nodes.get("#overview-attention").innerHTML;
  assert.ok(html.includes("有付款结果未知") && html.includes("50+"));
  assert.ok(html.includes('data-setup-go="wallet"'));
});


test("saved model test errors separate lifecycle, authorization, inactive resources and output failures", () => {
  const {sandbox}=context();
  vm.runInContext(functionsBetween("const describeRequestError =", "function showSection("),sandbox);
  for(const [code,word] of [
    ["model_test_lifecycle_blocked","不会为测试自动唤醒"],
    ["model_test_state_conflict","调用状态限制"],
    ["model_test_resource_inactive","已停用或撤销"],
    ["model_test_not_authorized","授权"],
    ["model_test_output_invalid","不等于 API Key 无效"],
  ]) {
    const text=vm.runInContext(`describeRequestError({code:${JSON.stringify(code)}})`,sandbox);
    assert.ok(text.includes(word),code);
    assert.ok(!text.includes("信息不完整"),code);
  }
  assert.ok(source.includes("受授权与预算限制，最多发送一次请求"));
});

test("runtime samples explain resource groups, terminal waits and unknown billing evidence", () => {
  const {sandbox,nodes}=observationContext();
  vm.runInContext(functionsBetween("function summaryRows(", "const integerFormatter"),sandbox);
  sandbox.renderRuntimeObservation({database_observation:"ok",resources:{},
    cognition:{enabled:true},loop:{reason_code:"resting"},
    model_sample:{call_limit:100,calls:3,attempts:3,succeeded_calls:3,failed_calls:0,unknown_calls:0,
      pending_calls:0,operator_test_calls:1,unknown_call_reasons:{provider_http_502:6},
      by_resource:[{resource_id:"<script>bad</script>",pool:"economy",model:"<img>",
        succeeded:3,failed:0,unknown:0,pending:0,operator_tests:1}]},
    waiting_sample:{record_limit:100,records:100,truncated:true,active:0,terminal_parent:95,
      cancelled:5,missing_parent:0}},null);
  const text=nodes.get("#cognition-summary").innerHTML;
  assert.ok(text.includes("所属业务已终结 95"));
  assert.ok(text.includes("历史取消 5") && text.includes("已截断，非全量"));
  assert.ok(text.includes("管理员测试 1") && text.includes("不代表自主业务完成"));
  assert.ok(text.includes("不证明供应商未执行或未计费"));
  assert.ok(!text.includes("<script>") && !text.includes("<img>"));
});


test("autonomy recovery explains temporary protection and real delivery states", () => {
  const {sandbox,nodes}=observationContext();
  vm.runInContext(functionsBetween("function summaryRows(", "const integerFormatter"),sandbox);
  const sample={database_observation:"ok",autonomy_observation:"ok",resources:{},cognition:{enabled:true},
    autonomy_recovery:{active:true,reserved_attempts_rolling_day:4},
    project_coordination:{records:[{project_id:"<img src=x>",reason:"help_delivery_pending",
      next_due_at:"2026-08-15T00:00:00Z"}]},
    world_poll_sample:{records:[{source_id:"fixture",last_attempt_at:null,last_success_at:null,
      last_change_at:null,checks:1,unchanged_checks:0}]}};
  sandbox.renderRuntimeObservation(sample,null);
  let html=nodes.get("#cognition-summary").innerHTML;
  assert.ok(html.includes("保守预留 4") && html.includes("非供应商账单"));
  assert.ok(html.includes("尚未确认送达") && !html.includes("求助已确认送达"));
  assert.ok(html.includes("&lt;img") && !html.includes("<img"));
  sample.autonomy_recovery.active=false;
  sandbox.renderRuntimeObservation(sample,null);
  html=nodes.get("#cognition-summary").innerHTML;
  assert.ok(html.includes("已自动退出临时限额"));
});

test("missing recovery evidence never implies normal autonomy", () => {
  const {sandbox,nodes}=observationContext();
  vm.runInContext(functionsBetween("function summaryRows(", "const integerFormatter"),sandbox);
  sandbox.renderRuntimeObservation({database_observation:"ok",autonomy_observation:"unavailable",
    resources:{},cognition:{enabled:true}},null);
  const html=nodes.get("#cognition-summary").innerHTML;
  assert.ok(html.includes("不按正常处理"));
  assert.ok(!html.includes("未触发，按正常资源预算运行"));
});


test("workflow service metadata distinguishes consideration from activity and escapes identifiers", () => {
  const {sandbox,nodes}=observationContext();
  vm.runInContext(functionsBetween("function summaryRows(", "const integerFormatter"),sandbox);
  sandbox.renderRuntimeObservation({database_observation:"ok",autonomy_observation:"ok",
    resources:{},cognition:{enabled:true},workflow_schedule:{turn:12,
      clock_status:"wall_clock_behind_history",workflows:{"<img>":{reason:"waiting_budget",
        last_considered_at:null,last_progress_at:null,next_due_at:null,did_execute:true,
        state_changed:true,evidence_gain:false,goal_progress:false,learning_eligible:true,
        wait_reason:null},evaluation:{reason:"outcome_progress",goal_progress:true},
        legacy:{reason:"old_record"}}}},null);
  const html=nodes.get("#cognition-summary").innerHTML;
  assert.ok(html.includes("流程状态变化不等于获得证据或目标进展"));
  assert.ok(html.includes("状态变化 是") && html.includes("新增证据 否"));
  assert.ok(html.includes("目标进度指标 无增长信号") && html.includes("可用于学习 是"));
  assert.ok(html.includes("目标进度指标 有增长信号（非目标验收）"));
  assert.ok(html.includes("目标进度指标 未知") && !html.includes("目标进展 已验证"));
  assert.ok(html.includes("时钟落后于历史"));
  assert.ok(html.includes("&lt;img") && !html.includes("<img>"));
});


test("shadow panel distinguishes proxy movement, counterevidence and phase receipts", () => {
  const {sandbox,nodes}=observationContext();
  vm.runInContext(functionsBetween("function summaryRows(", "const integerFormatter"),sandbox);
  const shadow={status:"ok",scope:"active_goal_shadow_v1",goal_limit:6,window:32,reviews_truncated:true,
    goals:[{reference:"<img>",legacy_progress:0.15,evaluations:4,legacy_increases:3,
      sources:3,unique_content:2,duplicates:1,candidate_runs:1,support_only:0,counter_only:1,
      mixed:0,unlinked:1,accepted_phases:1}],
    subject_calibration:{resolved:2,mean_brier:0.25,mean_bias:-0.2}};
  const render = goal_shadow => {
    sandbox.renderRuntimeObservation({database_observation:"ok",resources:{},cognition:{},goal_shadow},null);
    return nodes.get("#cognition-summary").innerHTML;
  };
  const html=render(shadow);
  for (const text of ["原进度 15.0%","仅反证 1","样本已截断","已验收项目阶段 1 个",
    "目标本身未独立验收","平均 Brier 0.2500","-20.0 个百分点","&lt;img"]) assert.ok(html.includes(text),text);
  assert.ok(!html.includes("<img>"));
  const replay=render({...shadow,review_history:"replaying"});
  assert.ok(replay.includes("暂不显示分类计数") && !replay.includes("仅支持"));
  const empty=render({...shadow,goals:[],subject_calibration:{resolved:0,mean_brier:null,mean_bias:null}});
  assert.ok(empty.includes("当前没有活跃目标") && empty.includes("不计为零误差"));
  for (const missing of [undefined,{status:"unavailable"}]) {
    const unavailable=render(missing);
    assert.ok(unavailable.includes("未取得可靠样本") && !unavailable.includes("平均 Brier"));
  }
});

test("milestone rows keep acceptance history separate from current support", () => {
  const {sandbox,nodes}=observationContext();
  vm.runInContext(functionsBetween("function summaryRows(", "const integerFormatter"),sandbox);
  const contract={reference:"<img>",criteria:2,status:"review_required",supported:0,held:2,
    milestones:[{position:1,kind:"exploration",criteria:1,state:"counterevidence"},
      {position:2,kind:"knowledge",criteria:1,state:"dependency_held"}]};
  sandbox.renderRuntimeObservation({database_observation:"ok",resources:{},cognition:{},
    goal_shadow:{status:"ok",scope:"active_goal_shadow_v1",goal_limit:6,window:32,
      goals:[{legacy_progress:0.4,accepted_phases:2,contract}]}},null);
  const html=nodes.get("#cognition-summary").innerHTML;
  for (const text of ["已验收项目阶段 2 个","当前有依据 0/2","关联反证","前置条件未满足","&lt;img"]) assert.ok(html.includes(text),text);
  assert.ok(!html.includes("<img>"));
  assert.equal(sandbox.milestoneRows(undefined).length,0);
  assert.match(sandbox.milestoneRows({status:"no_sampled_contract"})[0][1],/未采到/);
  assert.match(sandbox.milestoneRows({status:"unavailable"})[0][1],/未作判断/);
});

test("independent goal terms display historical holds without claiming success", () => {
  const {sandbox}=observationContext();
  assert.equal(sandbox.independentGoalRows(undefined).length,0);
  const rule={reference:"new",previous:"old",first_revision:5,status:"counterevidence",observations:4,
    distinct_contents:3,invalid:0,excluded:1,objections:2,unresolved:1,corroborated:1};
  const text=sandbox.independentGoalRows(rule)[0][1];
  for (const t of ["前版 old","反证待复核","待复核 1/2","不等于目标达成"]) assert.ok(text.includes(t));
  assert.match(sandbox.independentGoalRows({status:"replaying"})[0][1],/暂不认可/);
  assert.match(sandbox.milestoneRows({status:"prior_version"})[0][1],/不沿用/);
});

function walletAutomationContext(automation, rejected = false) {
  const { sandbox, nodes } = context({
    walletPolicyLoadVersion: 0, renderWalletPolicy() {},
    request: async (path) => {
      if (path === "/api/admin/wallet-policy") return {};
      if (rejected) throw new Error("synthetic unavailable");
      return automation;
    },
  });
  vm.runInContext(functionsBetween("const walletFailureReasonLabels =", "const providerHealthStateLabels ="), sandbox);
  return { sandbox, nodes };
}

test("wallet observation errors never render zero pending or no failures", async () => {
  for (const execution_observation of [undefined, { status: "unavailable" }]) {
    const { sandbox, nodes } = walletAutomationContext({
      status: "disabled", execution_observation, pending_reason_counts: null, latest_failure: null,
    });
    await sandbox.loadWalletPolicy();
    assert.ok(nodes.get("#wallet-automation-status").textContent.includes("未知"));
    assert.ok(!nodes.get("#wallet-automation-status").textContent.includes("待处理 0"));
    assert.ok(nodes.get("#wallet-automation-failure").textContent.includes("未读取"));
    assert.ok(!nodes.get("#wallet-automation-failure").textContent.includes("暂无"));
  }
});

test("wallet observations distinguish a verified empty result and a real unknown delivery", async () => {
  const automation = { status: "disabled", execution_observation: { status: "ok" },
    pending_reason_counts: {}, latest_failure: null, emergency_paused: false };
  const { sandbox, nodes } = walletAutomationContext(automation);
  await sandbox.loadWalletPolicy();
  assert.ok(nodes.get("#wallet-automation-status").textContent.includes("待处理 0"));
  assert.ok(nodes.get("#wallet-automation-failure").textContent.includes("暂无"));
  automation.pending_reason_counts = { broadcast_unknown: 2 };
  automation.latest_failure = { reason_code: "broadcast_unknown", status: "unknown",
    requires_reconciliation: true, updated_at: "2026-08-15T00:00:00Z" };
  await sandbox.loadWalletPolicy();
  assert.ok(nodes.get("#wallet-automation-status").textContent.includes("待处理 2"));
  assert.ok(nodes.get("#wallet-automation-failure").textContent.includes("需人工对账"));
});

test("failed wallet refresh clears a stale healthy failure message", async () => {
  const { sandbox, nodes } = walletAutomationContext({}, true);
  sandbox.$("#wallet-automation-failure").textContent = "暂无待处理的付款失败或未知结果。";
  await sandbox.loadWalletPolicy();
  assert.ok(nodes.get("#wallet-automation-failure").textContent.includes("未读取"));
  assert.ok(!nodes.get("#wallet-automation-failure").textContent.includes("暂无"));
});


function recoveryContext(extra = {}) {
  const value = context({window:{prompt:()=>"Verified incomplete local attempt",confirm:()=>true}, ...extra});
  vm.runInContext(functionsBetween("const projectRecoveryRecords =", "async function loadRuntime("), value.sandbox);
  return value;
}
const recoveryRow = {execution_id:"interrupted",project_id:"project",phase_id:"phase",
  status:"unknown",execution_type:"research_note",reason_code:"review_release_available",
  expected_fingerprint:"b".repeat(64),can_release:true};
const recoveryEvent = button => ({target:{closest:()=>button}});
const recoveryResult = (row = recoveryRow) => ({records:[row],runtime_paused:true,
  operations_drained:true,runtime_owned:true,migration_fenced:false,external_blockers:{}});

test("project recovery renders bounded metadata escaped and never invents success",()=>{
  const {sandbox,nodes}=recoveryContext();
  sandbox.renderProjectExecutionRecovery(recoveryResult({...recoveryRow,
    execution_id:'<unsafe>',can_release:false,reason:'private operator reason'}));
  const html=nodes.get("#project-recovery-list").innerHTML;
  assert.ok(html.includes("&lt;unsafe>"));
  assert.ok(!html.includes("<unsafe>"));
  assert.ok(!html.includes("private operator reason"));
  assert.ok(html.includes("原始状态 unknown"));
  assert.ok(html.includes("disabled"));
  const page=readFileSync(join(__dirname,"../../src/noyra/web/admin.html"),"utf8");
  assert.ok(page.includes('id="project-recovery-list"'));
  assert.ok(page.includes("不会重发未知请求或释放费用预留"));
});

test("project recovery submits exact snapshot once and cannot auto resume or retry",async()=>{
  const posts=[];
  const write=deferred();
  const {sandbox,nodes}=recoveryContext({request:async(path,options)=>{
    if(options?.method==="POST"){posts.push({path,body:JSON.parse(options.body)});return write.promise;}
    return recoveryResult({...recoveryRow,can_release:false,review_released:true,reason_code:"review_released"});
  }});
  sandbox.renderProjectExecutionRecovery(recoveryResult());
  const button={dataset:{projectRecovery:"interrupted"},disabled:false};
  const first=sandbox.releaseProjectExecutionReview(recoveryEvent(button));
  await sandbox.releaseProjectExecutionReview(recoveryEvent(button));
  assert.equal(posts.length,1);
  assert.equal(posts[0].path,"/api/admin/project-execution-recovery/release-review");
  assert.deepEqual(posts[0].body,{execution_id:"interrupted",expected_fingerprint:"b".repeat(64),reason:"Verified incomplete local attempt"});
  assert.equal(button.disabled,true);
  write.resolve({review_released:true});await first;
  assert.match(nodes.get("#project-recovery-action-status").textContent,/已交还自主审查/);
  assert.match(nodes.get("#project-recovery-list").innerHTML,/已放行自主审查/);
});

test("project recovery refuses cached rows from an old login",async()=>{
  let prompted=0,writes=0;
  const {sandbox}=recoveryContext({window:{prompt:()=>{prompted++;return "reason";},confirm:()=>true},request:async()=>{writes++;}});
  sandbox.renderProjectExecutionRecovery(recoveryResult());sandbox.adminSessionGeneration++;
  await sandbox.releaseProjectExecutionReview(recoveryEvent({dataset:{projectRecovery:"interrupted"}}));
  assert.equal(prompted,0);assert.equal(writes,0);
});

for(const failure of [false,true])test(`project recovery ignores old-session read (${failure})`,async()=>{
  const wait=deferred();const {sandbox,nodes}=recoveryContext({request:()=>wait.promise});
  const pending=sandbox.loadProjectExecutionRecovery();sandbox.adminSessionGeneration++;
  sandbox.$("#project-recovery-list").innerHTML="new-session";
  if(failure)wait.reject({status:401});else wait.resolve(recoveryResult());
  await pending;assert.equal(nodes.get("#project-recovery-list").innerHTML,"new-session");
});

test("project recovery old-session write cannot repaint the new session",async()=>{
  const wait=deferred();let calls=0;
  const {sandbox,nodes}=recoveryContext({request:()=>{calls++;return wait.promise;}});
  sandbox.renderProjectExecutionRecovery(recoveryResult());
  const pending=sandbox.releaseProjectExecutionReview(recoveryEvent({dataset:{projectRecovery:"interrupted"}}));
  sandbox.adminSessionGeneration++;sandbox.$("#project-recovery-action-status").textContent="new-session";
  wait.resolve({review_released:true});await pending;
  assert.equal(nodes.get("#project-recovery-action-status").textContent,"new-session");assert.equal(calls,1);
});

test("project recovery explains committed release when refresh fails and disables stale actions",async()=>{
  let calls=0;
  const {sandbox,nodes}=recoveryContext({request:async()=>{if(++calls>1)throw new Error("offline");return {};}});
  sandbox.renderProjectExecutionRecovery(recoveryResult());
  const event=recoveryEvent({dataset:{projectRecovery:"interrupted"}});
  await sandbox.releaseProjectExecutionReview(event);
  assert.match(nodes.get("#project-recovery-action-status").textContent,/已放行；读取更新失败/);
  assert.equal(nodes.get("#project-recovery-list").innerHTML,"");
  await sandbox.releaseProjectExecutionReview(event);assert.equal(calls,2);
});


test("recovery exit explains fixed conditions and checker failures without trusting injected labels",()=>{
  const {sandbox,nodes}=observationContext();
  const observation={format:"noyra-runtime-observation/v1",autonomy_observation:"ok",lifecycle:"active",
    cognition:{enabled:true},resources:{},autonomy_recovery:{active:true,reserved_attempts_rolling_day:6,
      last_health_evaluated_at:"2026-11-04T12:00:00+00:00",clock_status:"wall_clock_behind_history",
      exit_conditions:[{code:"wall_clock",satisfied:false,unmet_since:"2026-11-04T11:59:59+00:00",observed_at:"2026-11-04T11:59:59+00:00"},
        {code:"<unsafe>",label:"private injected label",satisfied:false,observed_at:"2026-11-04T12:00:00+00:00"}]},
    integrity_watchdog:{status:"escalated",consecutive_failures:5,escalated:true,next_retry_at:"2026-11-04T12:30:00+00:00"}};
  sandbox.renderRuntimeObservation(observation,{lifecycle:{state:"active"}});
  const html=nodes.get("#cognition-summary").innerHTML;
  assert.match(html,/墙钟追平历史：未满足/);
  assert.match(html,/不重开预算/);
  assert.match(html,/已升级告警/);
  assert.match(html,/尚无|未识别条件/);
  assert.ok(!html.includes("<unsafe>")&&!html.includes("private injected label"));
});


test("chat distinguishes local replies and unscheduled delivery without claiming a send", () => {
  const { sandbox, nodes } = context({
    chat: { rows: [
      { interaction_id:"local", direction:"outgoing", channel:"web", status:"sent", content:"Local reply", created_at:"2026-11-06T00:00:00Z", communication_status:"local_available", delivery_statuses:[] },
      { interaction_id:"help", direction:"outgoing", channel:"web", status:"sent", content:"Help", created_at:"2026-11-06T00:00:00Z", communication_status:"not_scheduled", delivery_statuses:[] },
      { interaction_id:"delivered", direction:"outgoing", channel:"email", status:"sent", content:"Email", created_at:"2026-11-06T00:00:00Z", communication_status:"delivered", delivery_statuses:["delivered"] },
    ] }, chatStatus: { sent:"已生成回复" },
  });
  vm.runInContext(functionsBetween("function renderChatMessages()", "async function loadChatMessages("), sandbox);
  sandbox.renderChatMessages();
  const html=nodes.get("#mailbox-list").innerHTML;
  assert.match(html,/回复已保存在本站/);
  assert.match(html,/尚无外部投递记录/);
  assert.match(html,/平台已接收/);
  assert.doesNotMatch(html,/已发送/);
});


test("truncated delivery observation remains visible even with zero sampled unresolved work", () => {
  const { sandbox, nodes } = context({ runtimeExplanation: () => ["Recent activity", "Synthetic", "runtime"] });
  vm.runInContext(functionsBetween("async function loadOverview()", "function renderModelObservability("), sandbox);
  sandbox.renderOverviewAttention({
    format:"noyra-runtime-observation/v1", database_observation:"ok",
    cognition:{enabled:true}, loop:{reason_code:"recent_success"},
    attention:{unresolved_deliveries:{count:0,more:false,truncated:true,sampled:100,record_limit:100}},
  });
  const html=nodes.get("#overview-attention").innerHTML;
  assert.match(html,/投递摘要只覆盖近期样本/);
  assert.match(html,/较早投递尚未包含/);
  assert.doesNotMatch(html,/有外部投递需要核对/);
});


test("retention distinguishes structural baseline from advisory preservation coverage", () => {
  const { sandbox, nodes } = context();
  sandbox.$("#retention-settings-form").querySelectorAll=()=>[];
  vm.runInContext(functionsBetween("function renderRetention(", "async function loadRetention("),sandbox);
  sandbox.renderRetention({settings:{revision:0},lifecycle_diagnostics:{
    policy_coverage:{implemented_retention_objects:18,documented_domain_objects:9,preservation_only_objects:218,unreviewed_objects:1},
    structural_drift:{status:"matches_baseline"},
  }});
  let html=nodes.get("#retention-summary").innerHTML;
  assert.match(html,/待审 1 项/);
  assert.match(html,/不代表完整结构检查或全部保留策略已审核/);
  assert.match(html,/不阻断正常认知/);
  sandbox.renderRetention({settings:{revision:0},lifecycle_diagnostics:{status:"unavailable"}});
  html=nodes.get("#retention-summary").innerHTML;
  assert.match(html,/暂未取得，不按零项处理/);
  assert.doesNotMatch(html,/待审 0 项/);
});

test("retention displays actual per-table limits and distinguishes missing capacity", () => {
  const { sandbox, nodes } = context();
  sandbox.$("#retention-settings-form").querySelectorAll=()=>[];
  vm.runInContext(functionsBetween("function renderRetention(", "async function loadRetention("),sandbox);
  sandbox.renderRetention({settings:{revision:0},evidence_capacity:{
    blocked:false, core_warning_threshold_percent:80,
    core_near_limit:[{table:"waiting_cognitive_task_revisions", count:8, limit:10, remaining:2}],
  }});
  assert.match(nodes.get("#retention-summary").innerHTML,/临近上限：waiting_cognitive_task_revisions/);
  assert.match(nodes.get("#retention-summary").innerHTML,/8 \/ 10 行 · 剩余 2 行/);
  sandbox.renderRetention({settings:{revision:0},evidence_capacity:{blocked:false}});
  assert.deepEqual(JSON.parse(nodes.get("#retention-summary").innerHTML)
    .find(([label])=>label==="核心证据容量预警"), ["核心证据容量预警", "未读取"]);
  assert.doesNotMatch(nodes.get("#retention-summary").innerHTML,/剩余 2 行/);
});


for (const [semantics,mode] of [["legacy_bindings","dual_review"],
    ["independent_principals","dual_review"],["independent_principals","disabled"]]) {
  test(`migration identity labels follow server configuration: ${semantics}/${mode}`,async()=>{
    const independent=semantics==="independent_principals";
    const label=independent ? "独立账户复核" : "凭据确认（兼容模式）";
    const policy={revision:1,approval_mode:mode,review_semantics:mode==="dual_review" ? semantics : mode,
      dual_review_semantics:semantics,allowed_target_ids:[],allowed_regions:[]};
    const proposals=[{proposal_id:"synthetic-proposal",approval_mode:"dual_review",review_semantics:semantics,
      status:"awaiting_approval",approval_count:1,required_approvals:2,approvals:[]}];
    const {sandbox}=context({request:async path=>path.endsWith("policy") ? policy : path.endsWith("proposals") ? proposals : []});
    const option={textContent:"old label"};
    sandbox.$("#migration-approval-mode").querySelector=()=>option;
    vm.runInContext(functionsBetween("async function loadMigration(","function summaryRows("),sandbox);
    await sandbox.loadMigration();
    assert.equal(option.textContent,label);
    assert.match(sandbox.$("#migration-review-help").textContent,independent ? /稳定账户身份/ : /服务端凭据角色/);
    assert.match(sandbox.$("#migration-proposal-list").innerHTML,independent ? /独立账户复核：1\/2/ : /凭据确认：1\/2/);
    if(mode==="dual_review")assert.ok(sandbox.$("#migration-policy-summary").innerHTML.includes(label));
  });
}

test("identity label refresh preserves a dirty single-operator draft",async()=>{
  const {sandbox}=context({request:async path=>path.endsWith("policy") ? {
    revision:2,approval_mode:"disabled",review_semantics:"disabled",dual_review_semantics:"independent_principals"
  } : []});
  const form=sandbox.$("#migration-policy-form"),select=sandbox.$("#migration-approval-mode");
  form.dataset={revision:"1",dirty:"1"};form.elements=[select];select.value="self_attested";
  const option={textContent:"old"};select.querySelector=()=>option;
  vm.runInContext(functionsBetween("async function loadMigration(","function summaryRows("),sandbox);
  await sandbox.loadMigration();
  assert.equal(form.dataset.revision,"1");assert.equal(select.value,"self_attested");
  assert.equal(option.textContent,"独立账户复核");
});


test("admin reads time out during body transfer; writes get no read timeout", async () => {
  let expire, cleared = 0, requests = 0;
  const { sandbox } = requestContext({
    setTimeout: callback => { expire = callback; return 1; }, clearTimeout: () => cleared++,
    fetch: async (_, options) => {
      requests++;
      if (options.method === "POST") {
        assert.equal(options.signal, undefined);
        return {ok:true,json:async()=>({saved:true})};
      }
      return {ok:true,json:() => new Promise((_,reject)=>options.signal.addEventListener("abort",()=>reject(options.signal.reason)))};
    },
  });
  const read = sandbox.request("/read");
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(typeof expire, "function");
  expire();
  await assert.rejects(read, error=>error.code==="admin_read_timeout");
  assert.equal(cleared,1);
  assert.equal((await sandbox.request("/write",{method:"POST"})).saved,true);
  assert.equal(requests,2);
  assert.equal(cleared,1);
});

test("unrelated upgrade status stops automatic polling without releasing the original task", async () => {
  let now=1, scheduled=0;
  const {sandbox,nodes}=context({AbortController,Date:{now:()=>now},upgradeTaskId:"expected",upgradePollController:null,upgradePollTimer:null,upgradePollDelay:3000,
    setTimeout:()=>++scheduled,clearTimeout:()=>{},request:async()=>({task_id:"other",status:"completed"})});
  vm.runInContext(functionsBetween("let upgradeTaskMismatchSince = null;", "async function loadUpgradeCheck("),sandbox);
  vm.runInContext('csrfToken="synthetic-session"; upgradeTaskId="expected";',sandbox);
  await sandbox.pollUpgradeStatus();
  assert.equal(scheduled,1);
  sandbox.upgradePollTimer=null;
  now+=700000;
  await sandbox.pollUpgradeStatus();
  assert.equal(scheduled,1);
  assert.equal(sandbox.upgradeTaskId,"expected");  assert.equal(scheduled,1);
  assert.equal(sandbox.upgradeTaskId,"expected");
  assert.equal(nodes.get("#start-upgrade").disabled,true);
  assert.match(nodes.get("#upgrade-status-label").textContent,/未知/);
});


test("runtime queue distinguishes sample, ledger holds, genesis and missing evidence", () => {
  const {sandbox,nodes}=observationContext();
  vm.runInContext(functionsBetween("function summaryRows(", "const integerFormatter"),sandbox);
  const lane={records:32,truncated:true,candidate:25,blocked:2,cooling:3,deferred:1,dependent:1,successful:4};
  const sample={status:"ok",limit:32,world:lane,review:{...lane,candidate:27,deferred:0,dependent:0},phase:"goal_seeding",last_recovered_at:null};
  const render = queue_sample => {
    sandbox.renderRuntimeObservation({database_observation:"ok",resources:{},cognition:{},queue_sample},null);
    return nodes.get("#cognition-summary").innerHTML;
  };
  const html=render(sample);
  for (const text of ["待处理 32（已截断，非总量）","同源等待 1","退避 3","已有成功调用 4","候选 27","须核对当前周期回执","未见延期后"]) assert.ok(html.includes(text),text);
  for (const invalid of [undefined,{status:"unavailable"},{...sample,review:null},{...sample,world:{...lane,candidate:30}}]) {
    assert.ok(render(invalid).includes("未取得可靠队列样本"));
  }
});


test("goal progress comparison is conservative and uses fixed display labels", () => {
  const {sandbox}=observationContext();
  const render = progress_comparison => JSON.stringify(sandbox.goalShadowRows({status:"ok",scope:"active_goal_shadow_v1",goals:[{legacy_progress:0.8,progress_comparison}]}));
  assert.ok(render("increase_without_corroboration").includes("尚未见关联信念"));
  assert.ok(render("different_scope").includes("不直接比较"));
  assert.ok(render("review_evidence").includes("不自动下调"));
  assert.ok(!render("<private>").includes("<private>"));
});


test("exploration separates verified reads, review links, settlement and unknown usage", () => {
  const {sandbox}=observationContext();
  const run={suggested:"aaaaaaaaaa",actual:"bbbbbbbbbb",benefit:"candidate_sources_only",verified:true,
    reads:4,clean:3,distinct:2,also_in_newer_runs:1,analyzed:2,support:1,counter:1,forecasts:2,resolved:1,missing_receipts:1,tokens:"590",usage_complete:false,unsettled:1};
  const render = r => JSON.stringify(sandbox.explorationRows({status:"ok",runs:[r],limit:8,suggested_only:1,truncated:true}));
  for (const text of ["已截断","发现候选信源","同目标较新轮次","支持引用 1、反证引用 1","已结算 1","用量不完整","不代表预测正确"]) assert.ok(render(run).includes(text),text);
  assert.ok(render({...run,verified:false}).includes("不推断后续收益"));
  assert.ok(render({...run,support:null}).includes("信念历史未就绪"));
  assert.ok(render({...run,resolved:9}).includes("不按零处理"));
  assert.ok(!render({...run,actual:"private text"}).includes("private text"));
});

function upgradeSubmissionContext(request) {
  const { sandbox, nodes } = context({
    crypto: { randomUUID: () => "request-1", subtle: require("node:crypto").webcrypto.subtle },
    TextEncoder, AbortController, request, upgradeTaskId: null, upgradeStatusAvailable: true,
    upgradeCheckResult: {update_available: true, latest: {sha: "a".repeat(40)}},
    upgradePollController: null, upgradePollTimer: null, upgradePollDelay: 3000,
    setTimeout: () => 1, clearTimeout: () => {},
  });
  vm.runInContext(functionsBetween("let upgradeTaskMismatchSince = null;", "function renderModelKey("), sandbox);
  Object.assign(sandbox.$("#upgrade-confirmation"), {showModal() {}, close() {}});
  sandbox.requestUpgradeConfirmation();
  return {sandbox,nodes};
}

test("lost upgrade receipt reconciles only the pinned target and never resubmits", async () => {
  const expected = "348f5a8d9e0b2c1722503f92f9f6812d";
  let writes = 0, target = "b".repeat(40);
  const {sandbox,nodes} = upgradeSubmissionContext(async (path, options) => {
    if (options?.method === "POST") {
      writes++;
      assert.equal(JSON.parse(options.body).idempotency_key, "request-1");
      throw new Error("lost receipt");
    }
    return {status:"failed", task_id:expected, target_sha:target};
  });
  await Promise.all([sandbox.confirmUpgrade(),sandbox.confirmUpgrade()]);
  assert.equal(sandbox.upgradeTaskId, expected);
  assert.match(nodes.get("#upgrade-status-label").textContent, /未知/);
  await sandbox.pollUpgradeStatus();
  assert.equal(sandbox.upgradeTaskId, expected);
  assert.equal(nodes.get("#start-upgrade").disabled,true);
  await sandbox.confirmUpgrade();
  target = "a".repeat(40);
  await sandbox.pollUpgradeStatus();
  assert.equal(sandbox.upgradeTaskId,null);
  assert.equal(writes,1);
});

test("changed upgrade target or expired session cannot submit a stale confirmation", async () => {
  let writes = 0;
  const {sandbox,nodes} = upgradeSubmissionContext(async () => {writes++;});
  sandbox.upgradeCheckResult.latest.sha = "b".repeat(40);
  await sandbox.confirmUpgrade();
  assert.match(nodes.get("#upgrade-status").textContent,/重新检查/);
  sandbox.requestUpgradeConfirmation();
  const submitting = sandbox.confirmUpgrade();
  sandbox.adminSessionGeneration++;
  await submitting;
  assert.equal(writes,0);
});

test("research window separates planned rest, repeated material, evidence and incomplete fees", () => {
  const {sandbox} = observationContext();
  const usage = {planner_tokens:"200", auxiliary_tokens:"100", reserved_tokens:"70",
    provider_microusd:"1234567", estimated_microusd:"2300", legacy_microusd:"0",
    reserved_microusd:"900000", cost_complete:false, external_actions:1, partial:false};
  const run = {suggested:"aaaaaaaaaa",actual:"bbbbbbbbbb",benefit:"pending_evaluation",verified:true,
    reads:1,clean:1,distinct:1,analyzed:0,support:null,counter:null,forecasts:0,resolved:0,
    missing_receipts:0,tokens:"300",usage_complete:false,unsettled:1,usage};
  const coverage = [{reference:run.suggested,suggested:3,selected:0,distinct:null},
    {reference:run.actual,suggested:0,selected:3,distinct:1}];
  const sample = {status:"ok",runs:[run,run,run],limit:8,suggested_only:1,truncated:false,
    window:{coverage,waiting:0,pending:3,oldest_pending_at:"2026-01-01T00:00:00Z",distinct:1,analyzed_distinct:0}};
  const observation = {observed_at:"2026-01-01T02:00:00Z",autonomy:{status:"planned_sleep"},
    goal_shadow:{status:"ok",scope:"active_goal_shadow_v1",goals:[{reference:run.actual,progress_comparison:"review_evidence",accepted_phases:2}]}};
  const show = () => JSON.stringify(sandbox.explorationRows(sample,observation));
  for (const text of ["计划休息","最早待评研究已过去 120 分钟","多轮仅见同一份材料","实际选择 3 次","未选，不等于长期失访","反证或失效","已验收阶段 2","不归因于本轮研究","1.234567","0.002300","0.900000","不计为已消费","费用不完整"]) assert.ok(show().includes(text),text);
  observation.autonomy.status = "blocked";
  observation.observed_at = "2025-12-31T00:00:00Z";
  usage.provider_microusd = "private-value";
  assert.match(show(),/运行受阻.*时长未知/);
  assert.ok(!show().includes("private-value"));
  coverage[1].reference = coverage[0].reference;
  assert.match(show(),/窗口证据不足/);
  assert.ok(!show().includes("已验收阶段 2"));
});

test("private inquiry and reading quality expose only bounded counts", () => {
  const {sandbox} = observationContext();
  const q = {status:"ok",limit:8,truncated:false,questions:2,with_goal:1,reviewed:1,reviews:3,counter:2,changes:2,overlap:1,withdrawals:1,topic:"private-value"};
  const show = () => JSON.stringify(sandbox.inquiryQualityRows(q));
  assert.match(show(),/候选目标.*涉及反证 2 轮.*变化 2 轮.*撤回假设 1 轮/);
  assert.ok(!show().includes("private-value"));
  q.changes = 3;
  assert.match(show(),/未核全/);
  const w = {hosts:2,largest_host:3,productive:2,distinct:3,analyzed_distinct:2,waiting:0,pending:0,coverage:[],tokens_per_analyzed:"151"};
  const run = {verified:true,clean:2,usage_complete:true,usage:{partial:false},unsettled:0,tokens:"151"};
  const render = () => JSON.stringify(sandbox.explorationWindowRows({window:w,runs:[run,run],suggested_only:0},{}));
  assert.match(render(),/2\/2 轮.*75%.*1\/4 次.*151 Tokens/);
  run.usage_complete=false;
  assert.ok(!render().includes("151 Tokens"));
  w.largest_host=4;
  assert.ok(!render().includes("正文获取"));
  run.verified=false;
  assert.match(render(),/阅读回执不完整/);
});

test("longer research view does not add overlapping windows or infer missing evidence", () => {
  const {sandbox} = observationContext();
  const trend = {status:"ok",limit:32,runs:14,waiting:0,pending:1,unprocessed:3,clean:14,distinct:1,
    since:"2026-01-01T00:00:00Z",until:"2026-01-14T00:00:00Z",unverified:0,oldest_pending_at:"2026-01-02T00:00:00Z",
    coverage:[{reference:"aaaaaaaaaa",suggested:7,selected:14},{reference:"bbbbbbbbbb",suggested:7,selected:0}]};
  const show = () => JSON.stringify(sandbox.researchTrendRows({exploration:{truncated:true},research_trend:trend,observed_at:trend.until}));
  assert.match(show(),/14 轮独立研究.*不重复相加.*17280 分钟.*去重 1 份.*bbbbbbbbbb/);
  trend.coverage[0].reference="private-label";
  assert.match(show(),/不能据此排除积压/);
  assert.ok(!show().includes("private-label"));
  const research = {reads:2,sources:2,distinct:1,repeated:1,support:1,counter:1};
  const render = () => JSON.stringify(sandbox.milestoneRows({milestones:[{position:1,kind:"knowledge",criteria:1,state:"counterevidence",research}]}));
  assert.match(render(),/前序已计入 1 份.*反证引用 1.*不证明目标修订/);
  research.counter = null;
  assert.match(render(),/复核历史未就绪/);
});

test("memory maintenance separates resource deferral from autonomy and clears stale data", () => {
  const {sandbox,nodes}=observationContext();
  const data={format:"noyra-runtime-observation/v1",database_observation:"ok",cognition:{enabled:true},lifecycle:"active",autonomy:{status:"running",blockers:[]}};
  sandbox.renderRuntimeObservation({...data,memory_maintenance:{status:"deferred",last_mode:"memory_fallback",fallback_reason:"pool_budget",consecutive_deferrals:2,retry_after_seconds:78}},{});
  const summary=nodes.get("#cognition-summary");
  assert.match(summary.innerHTML,/受限内存回退 · 共享预算不足/);
  assert.match(summary.innerHTML,/2 次 · 最早 78 秒后重试/);
  sandbox.renderRuntimeObservation(data,{});
  assert.doesNotMatch(summary.innerHTML,/共享预算不足|连续资源延期/);
});

test("cooperative scheduling distinguishes read-only checks and writer delays", () => {
  const {sandbox,nodes}=observationContext();
  const data={format:"noyra-runtime-observation/v1",database_observation:"ok",cognition:{enabled:true},lifecycle:"active",autonomy:{status:"running",blockers:[]}};
  sandbox.renderRuntimeObservation({...data,memory_maintenance:{status:"verified_idle",idle_checks:3}},{});
  const summary=nodes.get("#cognition-summary");
  assert.match(summary.innerHTML,/只读复核无变化，未新增整理轮次/);
  assert.match(summary.innerHTML,/3 次/);
  sandbox.renderRuntimeObservation({...data,memory_maintenance:{status:"yielded",writer_retry_seconds:17}},{});
  assert.match(summary.innerHTML,/最早 17 秒后重试/);
  assert.doesNotMatch(summary.innerHTML,/只读复核/);
});

test("budgeted maintenance shows memory retry separately from validation progress",()=>{
  const {sandbox,nodes}=observationContext();
  const data={format:"noyra-runtime-observation/v1",database_observation:"ok",cognition:{enabled:true},lifecycle:"active",autonomy:{status:"running",blockers:[]}};
  sandbox.renderRuntimeObservation({...data,memory_maintenance:{status:"pressure_wait",pressure:"critical",pressure_waits:2,retry_after_seconds:54}},{});
  const summary=nodes.get("#cognition-summary");
  assert.match(summary.innerHTML,/2 \/ 3 次 · 最早 54 秒后复查/);
  sandbox.renderRuntimeObservation({...data,memory_maintenance:{status:"validating",validated_rows:640}},{});
  assert.match(summary.innerHTML,/640 条/);
  assert.doesNotMatch(summary.innerHTML,/内存压力延期/);
});

test("growth separates evidence stages, keeps unknowns and fails closed on inconsistent counts", () => {
  const {sandbox}=observationContext();
  const world={calls:8,dispatched_calls:7,succeeded:5,failed:2,invalid_structure:1,unknown:1,committed:3,effect:2,rejected:1,unverified:1};
  const g={format:"growth/v1",as_of:"2026-12-01T00:00:00Z",
    pipeline:{status:"ok",limit:100,families:{world,private:{text:"secret"}},other_calls:1},
    exploration:{status:"ok",queries:[0,1],recent:[],leads:[0,9],fetched:[0,4],analyzed:[0,3],with_claims:[0,2],missing:[0,1]},
    interests:{status:"ok",sustain:[0,3],release:[0,1],reconsider:[0,0],uncertain:[0,0],with_search:[0,3],with_reading:[0,1],unattributed:[0,1]}};
  const text=()=>JSON.stringify(sandbox.growthRows(g));
  for (const v of ["8 / 7 / 5 / 3 / 2","2（1） / 1 / 0 / 1 / 1","4 / 3 / 2","3 / 1 / 1"]) assert.ok(text().includes(v),text());
  assert.doesNotMatch(text(),/secret/);
  world.effect=6;g.exploration.with_claims[1]=5;g.interests.with_reading[1]=6;
  assert.doesNotMatch(text(),/效果凭据|研究正文|非因果/);
});

test("growth compares retained windows, marks unknown prices and never renders raw notes", () => {
  const {sandbox} = observationContext();
  const g = {format:"growth/v1",as_of:"2026-12-01T00:00:00Z",
    coverage:{status:"ok",days:[12,30]},
    corrections:{status:"ok",changed:[0,1],contested:[1,7],retracted:[0,0]},
    topics:{status:"ok",active:1,gathering:0,candidates:0,paused:1,deferred:0,reasons:{idle:1},
      new:[0,2],links:[0,1],recent:[{ref:"abcde123",state:"active",observations:2,hypotheses:1,question:"private"}]},
    reading:{status:"ok",reads:[0,4],distinct:[0,3],hosts:[0,2],largest:[0,3],new_hosts:2},
    exploration:{status:"ok",queries:[0,1],recent:["123456ab"]},
    efficiency:{status:"ok",calls:[1,3],verified:[0,1],unverified:[1,0],cost:[0,10000],missing:[1,0],estimated:[0,1],outputs:[1,2]},
    interests:{status:"limited"},results:{status:"ok",comparisons:[1,2],deliveries:[0,1]}};
  const text = () => JSON.stringify(sandbox.growthRows(g));
  for (const label of ["新增争议","1 → 7","窗口不足","abcde123","123456ab","暂无新证据","0 → 2","无样本 → 75.0%","费用不全 → 估算 0.005","依据不全 → 估算 0.01","统计上限"]) assert.ok(text().includes(label),text());
  assert.ok(!text().includes("private"));
  g.topics.recent[0].ref="<img>";
  g.exploration.recent=["private"];
  g.efficiency.outputs=[0,0];g.efficiency.missing=[0,0];
  g.reading.largest=[0,5];g.results.deliveries=[0,Number.MAX_SAFE_INTEGER+1];
  assert.ok(text().includes("无产出 → 无产出"));
  assert.doesNotMatch(text(),/private|<img>|125%|abcde123|NaN|Infinity|独立验收/);
  assert.match(JSON.stringify(sandbox.growthRows(null)),/暂不可读/);
});

test("research history is opt-in, escaped, cleared and bound to the newest request", async () => {
  const pending=[];
  const {sandbox,nodes}=observationContext({request:path=>new Promise(resolve=>pending.push({path,resolve}))});
  vm.runInContext(functionsBetween("function summaryRows(","const integerFormatter"),sandbox);
  const ref="abcd0123456789ef";
  const catalog={format:"research-history/v1",items:[{ref,state:"active",question:"<private>"}]};
  const detail={question:"<private>",timeline:[],connections:[],reviews:[],reports:[{state:"reviewed",accepted_at:"t",
    cost:{known_microusd:{search:0,reading:120,review:0},calls:1,attempts:2,estimated:0,missing:["search"],total_microusd:null}}]};
  assert.equal(pending.length,0);
  const first=sandbox.loadResearchHistory();
  pending[0].resolve(catalog);await first;
  assert.doesNotMatch(nodes.get("#history-index").innerHTML,/<private>/);
  assert.match(nodes.get("#history-index").innerHTML,/&lt;private/);
  const older=sandbox.loadResearchHistory(ref),newer=sandbox.loadResearchHistory(ref);
  assert.equal(pending[1].path,"/api/admin/research-history?ref="+ref);
  pending[2].resolve({...catalog,detail});await newer;
  pending[1].resolve({...catalog,detail:{...detail,question:"outdated"}});await older;
  const text=nodes.get("#history-detail").innerHTML;
  assert.match(text,/费用不全：检索/);
  assert.doesNotMatch(text,/outdated|<private>/);
  const late=sandbox.loadResearchHistory(ref);
  sandbox.clearResearchHistory();pending[3].resolve({...catalog,detail});await late;
  assert.equal(nodes.get("#history-detail").innerHTML,"");
  assert.equal(nodes.get("#history-index").innerHTML,"");
  const loggedOut=sandbox.loadResearchHistory(ref);
  sandbox.adminSessionGeneration++;sandbox.csrfToken="";
  pending[4].resolve({...catalog,detail});await loggedOut;
  assert.equal(nodes.get("#history-detail").innerHTML,"");
});

test("research navigation preserves separate cursors, rejects invalid response positions and clears stale pages", async () => {
  const pending=[];
  const {sandbox,nodes}=observationContext({request:path=>new Promise(resolve=>pending.push({path,resolve}))});
  vm.runInContext(functionsBetween("function summaryRows(","const integerFormatter"),sandbox);
  const ref="0123456789abcdef",cursor="3230."+ref,report="0000000000000001";
  const catalog={format:"research-history/v1",items:[{ref,state:"active",question:"A"}],next_cursor:cursor};
  const detail={question:"A",timeline:[],connections:[],reviews:[],next_revision:4,next_report:report,
    reports:[{state:"reviewed",accepted_at:"t",cost:{known_microusd:{search:1,reading:2,review:3},
      calls:1,attempts:1,estimated:0,missing:["search"],issues:["older_plans","oversize","unsettled"],total_microusd:null}}]};
  const page=sandbox.loadResearchHistory("",cursor);
  assert.equal(pending[0].path,"/api/admin/research-history?cursor="+cursor);
  pending[0].resolve(catalog);await page;
  const index=nodes.get("#history-index"),body=nodes.get("#history-detail");
  assert.match(index.innerHTML,/返回最新课题.*下一页课题/);
  const selection=sandbox.loadResearchHistory(ref,cursor,"36",report);
  assert.equal(pending[1].path,`/api/admin/research-history?ref=${ref}&cursor=${cursor}&revision=36&report=${report}`);
  pending[1].resolve({...catalog,detail});await selection;
  assert.match(body.innerHTML,/更早的检索计划、超出读取上限、尚未结算/);
  assert.match(body.innerHTML,/不可相加.*全生命周期费用未核算/);
  assert.match(body.innerHTML,/data-revision="4" data-report="0000000000000001">更早的状态变化/);
  assert.match(body.innerHTML,/data-revision="36".*更早的报告.*返回最新记录/);
  const old=sandbox.loadResearchHistory(ref,cursor,4,report);
  const newest=sandbox.loadResearchHistory();
  pending[3].resolve({...catalog,items:[],next_cursor:null});await newest;
  pending[2].resolve({...catalog,detail});await old;
  assert.equal(body.innerHTML,"");assert.equal(index.innerHTML,"");
  for (const bad of [{next_cursor:'" onclick="bad'}, {detail:{...detail,next_revision:[4]}},
    {detail:{...detail,next_report:"not-a-reference"}}]) {
    const request=sandbox.loadResearchHistory(ref);
    pending.at(-1).resolve({...catalog,detail,...bad});await request;
    assert.equal(body.innerHTML,"");assert.equal(index.innerHTML,"");
    assert.match(nodes.get("#history-status").textContent,/无法核实/);
  }
});

test("growth preserves recent cohorts on portfolio overflow and never treats unknown calls as failures", () => {
  const {sandbox}=observationContext();
  const bucket={calls:4,known:2,succeeded:1,failed:1,invalid_structure:1,unknown:1,pending:1,small_sample:true};
  const end="2026-12-01T00:00:00Z";
  const g={format:"growth/v1",as_of:end,portfolio:{status:"limited"},
    inventory:{status:"ok",retained:514,recorded_states:{active:1,gathering:510,candidate:1,paused:1,deferred:1}},
    topics:{status:"ok",new:[0,1],links:[1,2],recent:[],new_directions:null},
    volume:{status:"ok",world_calls:1,attempts:2,versions:1,report_rows:3},
    monthly:{status:"ok",start:"2026-11-01T00:00:00Z",end,input_threshold:4096,small_sample_below:20,
      families:{sleep:{large:bucket}}},limits:{efficiency:"timeout"}};
  const text=()=>JSON.stringify(sandbox.growthRows(g));
  for (const hint of ["未逐条核实","1 / 510 / 1 / 1 / 1","统计上限","新建课题","0 → 1","本组查询超时",
    "睡眠反思","1/2（50.0%）","样本不足","未知 1，未终结 1","非验收数"]) assert.ok(text().includes(hint),text());
  bucket.known=3;
  assert.doesNotMatch(text(),/50.0%|睡眠反思|无匹配调用/);
  g.monthly.families={sleep:{invalid:bucket}};
  assert.doesNotMatch(text(),/无匹配调用|invalid/);
  g.monthly.families={};
  assert.match(text(),/无匹配调用/);
});


test("research history keeps evidence scoped to one hypothesis, not the receipt", () => {
  const {sandbox}=observationContext();
  vm.runInContext(functionsBetween("function summaryRows(","const integerFormatter"),sandbox);
  const at="2026-12-01T00:00:00Z";
  const a={slot:"A",level:4,reasons:[]},b={slot:"B",level:2,reasons:["counterevidence"]};
  const show=(patch={},state="reviewed")=>JSON.stringify(sandbox.historyRows({question:"Example",created_at:at,
    timeline:[],reviews:[],connections:[],reports:[{at,state,revision:2,accepted_at:at,
      evidence_review:{level:4,signals:[],findings:[a,b],...patch}}]}));
  assert.match(show(),/假设 A","L4 .*假设 B","L2 .*存在反对证据/);
  assert.match(show(),/历史交付（不等于结论成立）/);
  const reordered=show({findings:[{...b,statement:"Higher tide"},{...a,statement:"Thermal drift"}]});
  assert.match(reordered,/假设 B · Higher tide","L2 .*假设 A · Thermal drift","L4 /);
  assert.doesNotMatch(show({findings:[{...a,statement:"x".repeat(241)},b]}),/xxx/);
  assert.match(show({level:null,signals:["legacy"],findings:[]}),/旧版本未分级/);
  assert.match(show({level:2,signals:["same_organization"],findings:[{...a,level:2},b]}),/相同机构署名/);
  for (const text of [show({signals:["shared_identifier"]}),show({},"withdrawn"),show({findings:[a]}),
      show({findings:[a,a]}),show({findings:[a,{...a,slot:"B"}]}),show({findings:[a,{...b,slot:"secret"}]}),
      show({signals:["secret"]}),show({findings:[null,b]})]) {
    assert.match(text,/形成时的证据等级","不可确认/);
    assert.doesNotMatch(text,/secret|L4|最高等级/);
    assert.match(text,/历史交付/);
  }
});

test("delivery grades must reconcile separately with each period's version counts", () => {
  const {sandbox}=observationContext();
  const g={format:"growth/v1",as_of:"2026-12-01T00:00:00Z",
    results:{status:"ok",comparisons:[1,3],deliveries:[1,2]},
    delivery_levels:{L1:[0,0],L2:[0,1],L3:[0,0],L4:[0,1],legacy:[1,0]}};
  const levels=()=>sandbox.growthRows(g).find(r=>r[0].includes("最高等级"))?.[1];
  assert.equal(levels(),"0 / 0 / 0 / 0 / 1 → 0 / 1 / 0 / 1 / 0");
  g.limits={delivery_levels:"unavailable"};
  assert.equal(levels(),"分级暂不可读，交付统计仍有效");
  assert.match(JSON.stringify(sandbox.growthRows(g)),/通过交付条件.*1 → 2/);
  delete g.limits;
  g.delivery_levels.L4=[1,0];
  assert.equal(levels(),"暂不可读");
  g.results.status="limited";
  assert.equal(levels(),undefined);
});
