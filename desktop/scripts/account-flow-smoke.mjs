import { execFileSync, spawn } from "node:child_process";
import { createHash, generateKeyPairSync, randomBytes, sign, X509Certificate } from "node:crypto";
import { createServer } from "node:https";
import { mkdtemp, readFile, rm, stat, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { createRequire } from "node:module";
import { fileURLToPath } from "node:url";
import { _electron as electron } from "playwright-core";

import { assertMacosSmokeUnchanged, smokeKeychainArguments, stageMacosSmokeApp, treeDigest, verifyMacosSmokeApp } from "./macos-smoke-app.mjs";

const require = createRequire(import.meta.url);
const { CLOCK_SKEW_TOLERANCE_MS, signatureInput } = require("../electron/connection-profile.cjs");
const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const packageJson = JSON.parse(await readFile(path.join(ROOT, "package.json"), "utf8"));

function option(name) {
  const index = process.argv.indexOf(name);
  if (index === -1) return null;
  const value = process.argv[index + 1];
  if (!value || value.startsWith("--")) throw new Error(`desktop_smoke_option_missing:${name}`);
  return path.resolve(value);
}

let packagedExecutable = option("--packaged-executable");
let packagedTrustStore = option("--packaged-trust-store");
let packagedAccountDirectory = option("--packaged-account-directory");
const packagedOptions = [packagedExecutable, packagedTrustStore, packagedAccountDirectory];
if (packagedOptions.some(Boolean) && !packagedOptions.every(Boolean)) {
  throw new Error("desktop_account_flow_packaged_options_incomplete");
}
const rememberedSessionSmokeSupported = !(
  packagedExecutable && process.platform === "darwin"
);

const fail = (code, detail = "") => { throw new Error(detail ? `${code}:${detail}` : code); };

const DEFAULT_WAIT_TIMEOUT_MS = process.platform === "win32" ? 60_000 : 30_000;

async function waitFor(predicate, code, timeoutMs = DEFAULT_WAIT_TIMEOUT_MS, retryErrors = true) {
  const deadline = Date.now() + timeoutMs;
  let lastError = null;
  while (Date.now() < deadline) {
    try {
      const value = await predicate();
      if (value) return value;
    } catch (error) {
      if (!retryErrors) throw error;
      lastError = error;
    }
    await new Promise((resolve) => setTimeout(resolve, 100));
  }
  fail(code, lastError instanceof Error ? lastError.message : "timeout");
}

const temporaryRoot = await mkdtemp(path.join(tmpdir(), "bizhub-account-flow-"));
const trustStorePath = path.join(temporaryRoot, "trust.json");
const directoryConfigPath = path.join(temporaryRoot, "account-directory.json");
const userDataRoot = path.join(temporaryRoot, "user-data");
const savedAccountsPath = path.join(userDataRoot, "saved-accounts.v3.json");
const certificatePath = path.join(temporaryRoot, "certificate.pem");
const certificateKeyPath = path.join(temporaryRoot, "certificate-key.pem");

let directoryServer = null;
let electronApp = null;
let shellPage = null;
let displayActivity = null;
let certificatePinArgument = null;
let macosFixture = null;
let desktopStderr = "";
let originalPackagedTrustStore = null;
let originalPackagedAccountDirectory = null;

const directoryRequests = [];
const cloudLoginRequests = [];
const nativeWindowRoundtrips = [];
const issuedWorkspaceExpiries = [];
const workspaceFirstLoads = [];
let cloudLogoutRequests = 0;
let cacheMarkerRequests = 0;
let syntheticSid = randomBytes(16).toString("hex");

const readBody = (req) => new Promise((resolve) => {
  const chunks = [];
  req.on("data", (chunk) => chunks.push(chunk));
  req.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
});

const getState = () => shellPage.evaluate(() => window.bizhubDesktop.getState());

async function enterCredentials(accountId, password, remember = false) {
  return shellPage.evaluate(([a, p, r]) => {
    const account = document.querySelector('input[autocomplete="username"]');
    const pwd = document.querySelector('input[autocomplete="current-password"]');
    const box = document.querySelector('input[type="checkbox"]');
    if (!account || !pwd || !box) return false;
    account.value = a;
    account.dispatchEvent(new Event("input", { bubbles: true }));
    pwd.value = p;
    pwd.dispatchEvent(new Event("input", { bubbles: true }));
    box.checked = r;
    box.dispatchEvent(new Event("change", { bubbles: true }));
    account.form.requestSubmit();
    return true;
  }, [accountId, password, Boolean(remember)]);
}

async function waitForWindowVisibility(visible, code) {
  if (process.platform !== "darwin") {
    return waitFor(async () => (await electronApp.evaluate(({ BrowserWindow }) => BrowserWindow.getAllWindows().some((w) => w.isVisible()))) === visible, code);
  }
  const proc = electronApp?.process();
  if (!proc || !Number.isInteger(proc.pid) || proc.exitCode !== null) fail("desktop_account_flow_native_pid_missing");
  return waitFor(() => {
    if (proc.exitCode !== null) fail("desktop_account_flow_native_process_exited");
    const script = `ObjC.import("CoreGraphics");
      var list = ObjC.deepUnwrap(ObjC.castRefToObject($.CGWindowListCopyWindowInfo(1, 0)));
      if (!Array.isArray(list)) throw new Error("native_window_query_unavailable");
      JSON.stringify(list.filter(function(w) {
        return w.kCGWindowOwnerPID === ${proc.pid} && w.kCGWindowLayer === 0;
      }).map(function(w) { return w.kCGWindowNumber; }));`;
    const ids = JSON.parse(execFileSync("osascript", ["-l", "JavaScript", "-e", script], { encoding: "utf8", timeout: 5_000 }));
    if (!Array.isArray(ids) || ids.some((id) => !Number.isInteger(id) || id <= 0)) fail("desktop_account_flow_native_window_query_invalid");
    return (ids.length > 0) === visible ? ids : null;
  }, code, DEFAULT_WAIT_TIMEOUT_MS, false);
}

function recordNativeWindowRoundtrip(context, before, restored, pageWhenHidden) {
  if (process.platform !== "darwin") return;
  if (!restored.some((id) => before.includes(id))) fail("desktop_account_flow_native_window_identity_changed");
  nativeWindowRoundtrips.push({ context, before, hidden: [], restored, page_when_hidden: pageWhenHidden });
}

async function assertLocalInstanceMissing(code) {
  try {
    await stat(path.join(userDataRoot, "local-instance"));
    fail(code);
  } catch (error) {
    if (error?.code !== "ENOENT") throw error;
  }
}

async function stopDesktopProcess() {
  if (!electronApp) return;
  const app = electronApp;
  electronApp = null;
  shellPage = null;
  try {
    await app.close();
  } catch {
    const proc = app.process();
    if (proc && proc.exitCode === null) proc.kill("SIGKILL");
  }
}

async function quitDesktopProcess() {
  if (!electronApp) return;
  const proc = electronApp.process();
  if (proc.exitCode === null) {
    const exited = new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error("desktop_account_flow_quit_timeout")), 15_000);
      proc.once("exit", () => { clearTimeout(timer); resolve(); });
    });
    await shellPage.evaluate(() => window.bizhubDesktop.quitAppForSmoke());
    await exited;
  }
  electronApp = null;
  shellPage = null;
}

async function launchDesktopProcess() {
  const args = [
    certificatePinArgument,
    ...smokeKeychainArguments(),
    `--user-data-dir=${path.join(userDataRoot, "electron-profile")}`,
    ...(packagedExecutable ? [] : [ROOT]),
  ];
  electronApp = await electron.launch({
    executablePath: packagedExecutable || require("electron"),
    args,
    cwd: ROOT,
    env: {
      ...process.env,
      BIZHUB_DESKTOP_ACCOUNT_FLOW_SMOKE: "1",
      BIZHUB_DESKTOP_USER_DATA_ROOT: userDataRoot,
      NODE_EXTRA_CA_CERTS: certificatePath,
      ...(packagedExecutable ? {} : {
        BIZHUB_DESKTOP_ACCOUNT_DIRECTORY_CONFIG: directoryConfigPath,
        BIZHUB_DESKTOP_TRUSTED_KEYS: trustStorePath,
      }),
    },
  });
  desktopStderr = "";
  electronApp.process().stderr?.on("data", (chunk) => { desktopStderr = (desktopStderr + chunk).slice(-8192); });
  shellPage = await waitFor(
    () => electronApp.windows().find((p) => !p.isClosed() && p.url() === "bizhub-shell://app/") || null,
    "desktop_account_flow_debug_target_missing",
  );
}

const workspacePage = () => waitFor(
  () => electronApp.windows().find((p) => !p.isClosed() && p.url().includes("/workspace")) || null,
  "desktop_account_flow_workspace_debug_target_missing",
);
const workspaceTargetPresent = () => electronApp.windows().some((p) => !p.isClosed() && p.url().includes("/workspace"));

try {
  execFileSync("openssl", [
    "req", "-x509", "-newkey", "rsa:2048", "-nodes",
    "-keyout", certificateKeyPath, "-out", certificatePath,
    "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1", "-days", "1",
  ], { stdio: "ignore" });
  const { publicKey: certKey } = new X509Certificate(await readFile(certificatePath));
  certificatePinArgument = `--ignore-certificate-errors-spki-list=${createHash("sha256").update(certKey.export({ type: "spki", format: "der" })).digest("base64")}`;

  const now = Date.now();
  const { privateKey, publicKey } = generateKeyPairSync("ed25519");
  const keyId = "desktop-account-smoke-key";
  const descriptorTtlMs = 8_000;
  let workspaceOrigin = "";

  const issueEnvelope = () => {
    const expiresAt = issuedWorkspaceExpiries.length === 0
      ? Date.now() - CLOCK_SKEW_TOLERANCE_MS + descriptorTtlMs
      : Date.now() + descriptorTtlMs;
    const envelope = {
      schema_version: "bizhub.desktop-connection-envelope.v1",
      key_id: keyId,
      payload: {
        allowed_origins: [workspaceOrigin],
        application_url: `${workspaceOrigin}/workspace`,
        connection_id: "synthetic-enterprise",
        data_authority_mode: "cloud",
        display_name: "Synthetic Enterprise",
        expires_at: new Date(expiresAt).toISOString(),
        profile_id: "synthetic-profile",
        runtime_mode: "cloud",
        shell_min_version: "0.1.0",
      },
      signature: "",
    };
    envelope.signature = sign(null, signatureInput(envelope), privateKey).toString("base64url");
    issuedWorkspaceExpiries.push(expiresAt);
    return envelope;
  };

  directoryServer = createServer({ cert: await readFile(certificatePath), key: await readFile(certificateKeyPath) }, async (req, res) => {
    const { pathname } = new URL(req.url, workspaceOrigin);
    const hasSid = () => String(req.headers.cookie || "").split(/;\s*/).includes(`sid=${syntheticSid}`);
    if (req.method === "GET" && pathname === "/workspace") {
      workspaceFirstLoads.push(hasSid());
      res.writeHead(200, { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" });
      return res.end(`<!doctype html><html><body><main id="workspace-status">Workspace Login</main>
        <button id="workspace-logout" type="button">退出账号</button>
        <script>
          fetch("/api/method/bizhub_erp.api.desktop_boot", { credentials: "include" }).then((r) => {
            if (r.ok) document.getElementById("workspace-status").textContent = "Workspace Ready";
          });
          document.getElementById("workspace-logout").addEventListener("click", () => {
            void fetch("/api/method/logout", { method: "POST", credentials: "include", keepalive: true });
          });
        </script></body></html>`);
    }
    if (req.method === "GET" && pathname === "/cache-marker") {
      cacheMarkerRequests += 1;
      res.writeHead(200, { "Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=3600, immutable" });
      return res.end(`cache-marker-${cacheMarkerRequests}`);
    }
    if (req.method === "POST" && pathname === "/api/method/login") {
      const body = await readBody(req);
      cloudLoginRequests.push(body);
      if (JSON.parse(body).pwd !== "correct-cloud-password") {
        res.writeHead(401, { "Content-Type": "application/json" });
        return res.end('{"message":"Invalid Login. Try again."}\n');
      }
      syntheticSid = randomBytes(16).toString("hex");
      res.writeHead(200, { "Content-Type": "application/json", "Set-Cookie": `sid=${syntheticSid}; HttpOnly; Secure; SameSite=Lax; Path=/` });
      return res.end('{"message":"Logged In","full_name":"Synthetic Operator"}\n');
    }
    if (req.method === "GET" && pathname === "/api/method/bizhub_erp.api.desktop_boot") {
      res.writeHead(hasSid() ? 200 : 403, { "Content-Type": "application/json" });
      return res.end(hasSid() ? '{"message":{"user":"synthetic.operator@example.invalid"}}\n' : "{}\n");
    }
    if (req.method === "POST" && pathname === "/api/method/logout") {
      cloudLogoutRequests += 1;
      res.writeHead(200, { "Content-Type": "application/json", "Set-Cookie": "sid=Guest; HttpOnly; Secure; SameSite=Lax; Path=/" });
      return res.end("{}\n");
    }
    if (req.method !== "POST" || pathname !== "/v1/desktop/workspaces/resolve") {
      res.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
      return res.end("not found\n");
    }
    const body = await readBody(req);
    directoryRequests.push(body);
    const parsed = JSON.parse(body);
    if (parsed.account_id === "network.error") return req.socket.destroy();
    if (["unknown.account", "synthetic.operator@example.invalid"].includes(parsed.account_id)) {
      res.writeHead(404, { "Content-Type": "application/json" });
      return res.end("{}\n");
    }
    res.writeHead(200, { "Content-Type": "application/json" });
    res.end(`${JSON.stringify({
      schema_version: "bizhub.desktop-workspace-directory-response.v1",
      workspaces: parsed.account_id === "known.empty" ? [] : [issueEnvelope()],
      ...(parsed.account_id !== "known.empty" && parsed.include_erpnext_user === true
        ? { erpnext_user: "synthetic.operator@example.invalid" } : {}),
    })}\n`);
  });
  await new Promise((resolve, reject) => {
    directoryServer.once("error", reject);
    directoryServer.listen(0, "127.0.0.1", resolve);
  });
  workspaceOrigin = `https://127.0.0.1:${directoryServer.address().port}`;

  const trustStore = {
    schema_version: "bizhub.desktop-trust-store.v1",
    keys: [{
      algorithm: "Ed25519",
      key_id: keyId,
      public_key_pem: publicKey.export({ type: "spki", format: "pem" }),
      valid_from: new Date(now - 60_000).toISOString(),
      valid_until: new Date(now + 24 * 60 * 60_000).toISOString(),
    }],
  };
  await Promise.all([
    writeFile(trustStorePath, `${JSON.stringify(trustStore, null, 2)}\n`, { mode: 0o600 }),
    writeFile(directoryConfigPath, `${JSON.stringify({
      schema_version: "bizhub.desktop-account-directory.v1",
      resolve_url: `${workspaceOrigin}/v1/desktop/workspaces/resolve`,
    }, null, 2)}\n`, { mode: 0o600 }),
  ]);

  if (packagedExecutable) {
    [originalPackagedTrustStore, originalPackagedAccountDirectory] = await Promise.all([
      readFile(packagedTrustStore), readFile(packagedAccountDirectory),
    ]);
    const [expectedTrust, expectedDir] = await Promise.all([
      readFile(path.join(ROOT, "config", "trusted-connection-keys.json"), "utf8"),
      readFile(path.join(ROOT, "config", "account-directory.json"), "utf8"),
    ]);
    if (JSON.stringify(JSON.parse(originalPackagedTrustStore.toString("utf8"))) !== JSON.stringify(JSON.parse(expectedTrust))
      || JSON.stringify(JSON.parse(originalPackagedAccountDirectory.toString("utf8"))) !== JSON.stringify(JSON.parse(expectedDir))) {
      fail("desktop_account_flow_packaged_configuration_mismatch");
    }
    if (process.platform === "darwin") {
      macosFixture = await stageMacosSmokeApp({ executable: packagedExecutable, resources: path.dirname(packagedTrustStore), temporaryRoot });
      if (packagedTrustStore !== path.join(macosFixture.candidateApp, "Contents", "Resources", "trusted-connection-keys.json")
        || packagedAccountDirectory !== path.join(macosFixture.candidateApp, "Contents", "Resources", "account-directory.json")) {
        fail("desktop_account_flow_fixture_candidate_paths_invalid");
      }
      packagedExecutable = macosFixture.executable;
      packagedTrustStore = path.join(macosFixture.resources, "trusted-connection-keys.json");
      packagedAccountDirectory = path.join(macosFixture.resources, "account-directory.json");
    }
    await Promise.all([
      writeFile(packagedTrustStore, `${JSON.stringify(trustStore, null, 2)}\n`),
      writeFile(packagedAccountDirectory, await readFile(directoryConfigPath)),
    ]);
    if (macosFixture) {
      execFileSync("/usr/bin/codesign", ["--force", "--deep", "--sign", "-", macosFixture.app], { stdio: "inherit" });
      verifyMacosSmokeApp(macosFixture);
      macosFixture.sealedDigest = await treeDigest(macosFixture.app);
    }
  }

  if (process.platform === "darwin") {
    displayActivity = spawn("caffeinate", ["-d", "-u", "-t", "300"], { stdio: "ignore" });
    await new Promise((resolve, reject) => {
      displayActivity.once("spawn", resolve);
      displayActivity.once("error", reject);
    });
  }
  await launchDesktopProcess();

  const initial = await waitFor(async () => {
    const value = await shellPage.evaluate(() => ({
      text: document.body.innerText,
      passwords: document.querySelectorAll('input[type="password"]').length,
      remember: document.querySelectorAll('input[type="checkbox"]').length,
      updateRows: document.querySelectorAll('.update-row[role="status"]').length,
      overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    }));
    return value.text.includes("进入你的 BizHub") && value.passwords ? value : null;
  }, "desktop_account_flow_initial_ui_missing");
  if (initial.passwords !== 1 || initial.remember !== 1 || initial.updateRows !== 1 || initial.overflow > 2) fail("desktop_account_flow_initial_boundary_invalid");
  if (initial.text.includes("开始本地设置")) fail("desktop_account_flow_separate_local_entry_present");
  if (initial.text.includes("第一次使用，创建本机企业")) fail("desktop_account_flow_legacy_local_create_entry_present");
  if (initial.text.includes("先看看样板")) fail("desktop_account_flow_legacy_guest_entry_present");

  const defaultPrefs = await shellPage.evaluate(() => window.bizhubDesktop.getPreferences());
  if (defaultPrefs.theme !== "system" || defaultPrefs.density !== "standard" || defaultPrefs.zoomPercent !== 100
    || defaultPrefs.closeBehavior !== "background" || defaultPrefs.launchAtLogin !== false || defaultPrefs.automaticUpdates !== true) {
    fail("desktop_account_flow_default_preferences_invalid");
  }
  await shellPage.evaluate(() => window.bizhubDesktop.updatePreferences({ theme: "light" }));
  await waitFor(async () => (await shellPage.evaluate(() => document.documentElement.dataset.theme)) === "light", "desktop_account_flow_light_theme_not_applied");
  await shellPage.evaluate(() => window.bizhubDesktop.updatePreferences({ theme: "dark", density: "compact" }));
  await waitFor(async () => {
    const v = await shellPage.evaluate(() => ({ theme: document.documentElement.dataset.theme, density: document.documentElement.dataset.density }));
    return v.theme === "dark" && v.density === "compact";
  }, "desktop_account_flow_preferences_not_applied");
  await quitDesktopProcess();
  await launchDesktopProcess();
  await waitFor(async () => (await shellPage.evaluate(() => document.body.innerText)).includes("进入你的 BizHub"), "desktop_account_flow_preferences_restart_initial_ui_missing");
  const restartedPrefs = await shellPage.evaluate(() => window.bizhubDesktop.getPreferences());
  if (restartedPrefs.theme !== "dark" || restartedPrefs.effectiveTheme !== "dark" || restartedPrefs.density !== "compact"
    || await shellPage.evaluate(() => document.documentElement.dataset.theme) !== "dark") {
    fail("desktop_account_flow_preferences_not_persisted");
  }
  await assertLocalInstanceMissing("desktop_account_flow_startup_created_local_instance");

  if (!await enterCredentials("Charles.Example", "correct-cloud-password", false)) fail("desktop_account_flow_credentials_input_missing");
  await waitFor(async () => { const v = await getState(); return v.mode === "cloud" && v.status === "connected" ? v : null; }, "desktop_account_flow_cloud_not_connected", 45_000);
  const chrome = await shellPage.evaluate(() => ({ shellBar: document.querySelector(".shell-bar") !== null, startPage: document.querySelector(".unified-start") !== null }));
  if (chrome.shellBar || chrome.startPage) fail("desktop_account_flow_cloud_chrome_not_removed");
  if (directoryRequests.length !== 1 || directoryRequests[0].includes("password") || cloudLoginRequests.length !== 1
    || workspaceFirstLoads.length !== 1 || workspaceFirstLoads[0] !== true
    || JSON.parse(cloudLoginRequests[0]).pwd !== "correct-cloud-password"
    || JSON.parse(cloudLoginRequests[0]).usr !== "synthetic.operator@example.invalid") {
    fail("desktop_account_flow_credential_routing_invalid");
  }
  const firstDescriptorExpiresAt = issuedWorkspaceExpiries[0];
  if (!Number.isSafeInteger(firstDescriptorExpiresAt)) fail("desktop_account_flow_descriptor_expiry_missing");

  const wsBoot = await (await workspacePage()).evaluate(async () => ({
    boot: await fetch("/api/method/bizhub_erp.api.desktop_boot").then((r) => r.status),
    token: localStorage.getItem("token"),
    desktopInfo: await window.bizhubDesktop?.getInfo(),
  }));
  if (wsBoot.boot !== 200 || wsBoot.token !== null || wsBoot.desktopInfo?.schemaVersion !== "bizhub.desktop-cloud-info.v1"
    || wsBoot.desktopInfo?.mode !== "cloud" || wsBoot.desktopInfo?.appVersion !== packageJson.version) {
    fail("desktop_account_flow_direct_login_not_ready");
  }

  const dirBeforeBg = directoryRequests.length;
  const loginBeforeBg = cloudLoginRequests.length;
  const cloudWindowBefore = process.platform === "darwin" ? await waitForWindowVisibility(true, "desktop_account_flow_cloud_native_window_missing") : null;
  await shellPage.evaluate(() => window.bizhubDesktop.hideWindowForSmoke());
  await waitForWindowVisibility(false, "desktop_account_flow_window_not_hidden_in_background");
  const cloudPageWhenHidden = await shellPage.evaluate(() => document.visibilityState);
  if (!workspaceTargetPresent()) fail("desktop_account_flow_workspace_destroyed_in_background");
  await shellPage.evaluate(() => window.bizhubDesktop.restoreWindowForSmoke());
  const cloudWindowRestored = await waitForWindowVisibility(true, "desktop_account_flow_background_window_not_restored");
  recordNativeWindowRoundtrip("cloud", cloudWindowBefore, cloudWindowRestored, cloudPageWhenHidden);
  const bgState = await getState();
  if (bgState.mode !== "cloud" || bgState.status !== "connected" || directoryRequests.length !== dirBeforeBg
    || cloudLoginRequests.length !== loginBeforeBg || !workspaceTargetPresent()) {
    fail("desktop_account_flow_background_session_not_retained");
  }

  await shellPage.setViewportSize({ width: 960, height: 720 });
  if (await shellPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth) > 2) {
    fail("desktop_account_flow_compact_overflow");
  }
  await shellPage.setViewportSize({ width: 1280, height: 820 });

  await new Promise((resolve) => setTimeout(resolve, Math.max(0, firstDescriptorExpiresAt + CLOCK_SKEW_TOLERANCE_MS + 750 - Date.now())));
  const afterExpiry = await getState();
  if (afterExpiry.mode !== "cloud" || afterExpiry.status !== "connected" || !workspaceTargetPresent()) {
    fail("desktop_account_flow_connected_workspace_expired_with_descriptor");
  }
  await shellPage.evaluate(() => window.bizhubDesktop.disconnectWorkspace());
  await shellPage.evaluate(() => window.bizhubDesktop.connectEnterpriseWorkspace("synthetic-enterprise"));
  await waitFor(async () => ((await getState()).error === "profile_expired"), "desktop_account_flow_expired_descriptor_reconnect_not_rejected");
  if (workspaceTargetPresent()) fail("desktop_account_flow_expired_descriptor_reopened_workspace");
  await shellPage.evaluate(() => window.bizhubDesktop.switchAccount());

  const savedCloudBeforeFreshLogin = JSON.parse(await readFile(savedAccountsPath, "utf8")).accounts.find((a) => a.accountId === "charles.example");
  if (!savedCloudBeforeFreshLogin) fail("desktop_account_flow_saved_cloud_account_missing_before_fresh_login");
  if (!await enterCredentials("Charles.Example", "correct-cloud-password", false)) fail("desktop_account_flow_fresh_descriptor_input_missing");
  await waitFor(async () => { const v = await getState(); return v.mode === "cloud" && v.status === "connected" ? v : null; }, "desktop_account_flow_fresh_descriptor_not_connected", 45_000);
  await waitFor(async () => {
    const account = JSON.parse(await readFile(savedAccountsPath, "utf8")).accounts.find((item) => item.accountId === "charles.example");
    return account && account.savedAt !== savedCloudBeforeFreshLogin.savedAt ? account : null;
  }, "desktop_account_flow_fresh_login_account_not_persisted");
  if (issuedWorkspaceExpiries.length < 2 || issuedWorkspaceExpiries[1] <= firstDescriptorExpiresAt) fail("desktop_account_flow_fresh_descriptor_not_issued");
  await shellPage.evaluate(() => window.bizhubDesktop.disconnectWorkspace());
  await shellPage.evaluate(() => window.bizhubDesktop.switchAccount());

  const loginsBeforeEmpty = cloudLoginRequests.length;
  if (!await enterCredentials("known.empty", "not-sent", false)) fail("desktop_account_flow_empty_input_missing");
  await waitFor(async () => ((await getState()).error === "desktop_account_no_workspace"), "desktop_account_flow_empty_state_missing");
  if (cloudLoginRequests.length !== loginsBeforeEmpty) fail("desktop_account_flow_empty_fallback_invalid");
  await shellPage.evaluate(() => window.bizhubDesktop.switchAccount());
  if (!await enterCredentials("unknown.account", "not-sent", false)) fail("desktop_account_flow_unknown_input_missing");
  await waitFor(async () => ((await getState()).error === "desktop_account_not_found"), "desktop_account_flow_unknown_state_missing");
  if (cloudLoginRequests.length !== loginsBeforeEmpty) fail("desktop_account_flow_unknown_fallback_invalid");
  await assertLocalInstanceMissing("desktop_account_flow_unknown_created_local_instance");

  if (rememberedSessionSmokeSupported) {
    await stopDesktopProcess();
    await launchDesktopProcess();
    await waitFor(async () => shellPage.locator('input[type="password"]').count(), "desktop_account_flow_restart_initial_ui_missing");
    if (!await enterCredentials("synthetic.operator@example.invalid", "correct-cloud-password", true)) fail("desktop_account_flow_remembered_login_input_missing");
    await waitFor(async () => {
      const v = await getState();
      return v.mode === "cloud" && v.status === "connected" && v.rememberedLoginAvailable ? v : null;
    }, "desktop_account_flow_remembered_login_not_connected", 45_000);
    const rememberedBytes = await readFile(savedAccountsPath, "utf8");
    if (!rememberedBytes.includes("charles.example") || rememberedBytes.includes(syntheticSid)
      || !rememberedBytes.includes("bizhub.desktop-encrypted-session.v1") || rememberedBytes.includes("correct-cloud-password")) {
      fail("desktop_account_flow_remembered_session_invalid");
    }
    const beforeRestart = await (await workspacePage()).evaluate(async () => {
      const renewed = await fetch("/api/method/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ usr: "synthetic.operator@example.invalid", pwd: "correct-cloud-password" }),
      });
      document.cookie = "w1_session=remembered; Max-Age=3600; Secure; SameSite=Lax";
      localStorage.setItem("w1_session", "remembered");
      return { cookie: document.cookie, storage: localStorage.getItem("w1_session"), cache: await fetch("/cache-marker").then((r) => r.text()), renewed: renewed.ok };
    });
    if (!beforeRestart.cookie.includes("w1_session=remembered") || beforeRestart.storage !== "remembered" || !beforeRestart.renewed) {
      fail("desktop_account_flow_restart_marker_missing");
    }
    await waitFor(async () => (await readFile(savedAccountsPath, "utf8")) !== rememberedBytes, "desktop_account_flow_workspace_relogin_not_saved");
    const [cacheBefore, dirBeforeAuto, loginBeforeAuto, loadsBeforeAuto] = [cacheMarkerRequests, directoryRequests.length, cloudLoginRequests.length, workspaceFirstLoads.length];
    await quitDesktopProcess();
    await launchDesktopProcess();
    await waitFor(async () => {
      const v = await getState();
      return v.mode === "cloud" && v.status === "connected" && v.autoLoginStatus === "connected" ? v : null;
    }, "desktop_account_flow_auto_login_not_connected", 45_000);
    if (directoryRequests.length !== dirBeforeAuto + 1 || cloudLoginRequests.length !== loginBeforeAuto
      || workspaceFirstLoads.length !== loadsBeforeAuto + 1 || workspaceFirstLoads.at(-1) !== true) {
      fail("desktop_account_flow_auto_login_did_not_reuse_token");
    }
    const restartedSession = await (await workspacePage()).evaluate(async () => ({
      cookie: document.cookie,
      storage: localStorage.getItem("w1_session"),
      boot: await fetch("/api/method/bizhub_erp.api.desktop_boot").then((r) => r.status),
      cache: await fetch("/cache-marker").then((r) => r.text()),
    }));
    if (!restartedSession.cookie.includes("w1_session=remembered") || restartedSession.storage !== "remembered"
      || restartedSession.boot !== 200 || cacheMarkerRequests !== cacheBefore) {
      fail("desktop_account_flow_cross_restart_auto_login_invalid", JSON.stringify(restartedSession));
    }
    if (directoryRequests.some((body) => body.includes("password"))) fail("desktop_account_flow_directory_credential_leak_after_restart");
    await (await workspacePage()).locator("#workspace-logout").click();
    await waitFor(async () => ((await getState()).mode === "none"), "desktop_account_flow_workspace_logout_not_returned");
    const signedOutAccount = JSON.parse(await readFile(savedAccountsPath, "utf8")).accounts.find((a) => a.accountId === "charles.example");
    if (!signedOutAccount || signedOutAccount.session !== null) fail("desktop_account_flow_forget_did_not_clear_session");
    if (cloudLogoutRequests !== 1) fail("desktop_account_flow_cloud_logout_missing");
    if (!await enterCredentials("Charles.Example", "correct-cloud-password", false)) fail("desktop_account_flow_signed_out_login_input_missing");
    await waitFor(async () => ((await getState()).status === "connected"), "desktop_account_flow_signed_out_login_not_connected");
    const afterLogout = await (await workspacePage()).evaluate(async () => ({
      cookie: document.cookie,
      storage: localStorage.getItem("w1_session"),
      cache: await fetch("/cache-marker").then((r) => r.text()),
    }));
    if (afterLogout.cookie.includes("w1_session=") || afterLogout.storage !== null || cacheMarkerRequests !== cacheBefore + 1) {
      fail("desktop_account_flow_workspace_logout_did_not_clear_storage_and_cache");
    }
    await shellPage.evaluate(() => window.bizhubDesktop.switchAccount());
  } else {
    await shellPage.evaluate(() => window.bizhubDesktop.switchAccount());
    await waitFor(async () => (await shellPage.evaluate(() => document.body.innerText)).includes("进入你的 BizHub"), "desktop_account_flow_packaged_macos_login_reset_missing");
  }

  await assertLocalInstanceMissing("desktop_account_flow_created_unexpected_local_instance");
  process.stdout.write(`${JSON.stringify({
    status: "passed",
    shell_route: "bizhub-shell://app/",
    account_directory_requests: directoryRequests.length,
    cloud_password_logins: cloudLoginRequests.length,
    native_window_roundtrips: nativeWindowRoundtrips,
    remembered_session_auto_connected: rememberedSessionSmokeSupported,
    packaged: Boolean(packagedExecutable),
    viewports: ["1280x820", "960x720"],
  })}\n`);
} catch (error) {
  const proc = electronApp?.process();
  fail(
    error instanceof Error ? error.message : "desktop_account_flow_smoke_failed",
    `electron_exit=${proc?.exitCode ?? "pending"};signal=${proc?.signalCode ?? "none"};stderr=${desktopStderr}`,
  );
} finally {
  try {
    if (displayActivity?.pid && displayActivity.exitCode === null) {
      const exited = new Promise((resolve) => displayActivity.once("exit", resolve));
      displayActivity.kill();
      await exited;
    }
    await stopDesktopProcess();
    if (directoryServer) await new Promise((resolve) => directoryServer.close(resolve));
    if (process.platform !== "darwin" && packagedTrustStore && originalPackagedTrustStore) await writeFile(packagedTrustStore, originalPackagedTrustStore);
    if (process.platform !== "darwin" && packagedAccountDirectory && originalPackagedAccountDirectory) await writeFile(packagedAccountDirectory, originalPackagedAccountDirectory);
    if (macosFixture) await assertMacosSmokeUnchanged(macosFixture);
  } finally {
    await rm(temporaryRoot, {
      recursive: true,
      force: true,
      maxRetries: process.platform === "win32" ? 10 : 0,
      retryDelay: 200,
    });
  }
}
