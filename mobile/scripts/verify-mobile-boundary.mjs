import { signerFingerprint } from "../src/workspace-discovery.js";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash, createPublicKey } from "node:crypto";
import { existsSync } from "node:fs";
import { readdir, readFile } from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SCRIPT_DIR = path.dirname(fileURLToPath(import.meta.url));
const MOBILE_ROOT = path.resolve(SCRIPT_DIR, "..");
const REPO_ROOT = path.resolve(MOBILE_ROOT, "..");

const SKIP_DIRS = new Set([
  ".git",
  ".gradle",
  ".hvigor",
  "DerivedData",
  "Pods",
  "build",
  "dist-build",
  "node_modules",
  "oh_modules",
  "out",
]);

const TEXT_EXTENSIONS = new Set([
  ".cjs",
  ".css",
  ".d.ts",
  ".ets",
  ".gradle",
  ".html",
  ".java",
  ".js",
  ".json",
  ".json5",
  ".kt",
  ".md",
  ".mjs",
  ".pbxproj",
  ".plist",
  ".properties",
  ".sh",
  ".storyboard",
  ".swift",
  ".ts",
  ".txt",
  ".xcconfig",
  ".xml",
]);

const FORBIDDEN_SECRET_PATTERNS = [
  /-----BEGIN (?:RSA |EC |OPENSSH |ENCRYPTED )?PRIVATE KEY-----/,
  /gh[pousr]_[A-Za-z0-9]{30,}/,
  /AKIA[0-9A-Z]{16}/,
];

const FORBIDDEN_BINARY_SECRET_EXTENSIONS = new Set([
  ".cer",
  ".jks",
  ".keystore",
  ".mobileprovision",
  ".p12",
  ".p8",
  ".pfx",
]);

async function collectFiles(dir) {
  const out = [];
  if (!existsSync(dir)) return out;
  for (const entry of await readdir(dir, { withFileTypes: true })) {
    if (SKIP_DIRS.has(entry.name)) continue;
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      out.push(...await collectFiles(full));
    } else if (entry.isFile()) {
      out.push(full);
    }
  }
  return out;
}

function isInspectableTextFile(filePath) {
  const base = path.basename(filePath);
  if (base === "package-lock.json" || base === "LocalSigning.xcconfig") return false;
  if (base.endsWith(".d.ts")) return true;
  return TEXT_EXTENSIONS.has(path.extname(filePath).toLowerCase());
}

// 1. Scan mobile/ (including synced www/, ios/, android/, harmonyos-next/) and docs/mobile-internal-beta.md
const mobileFiles = await collectFiles(MOBILE_ROOT);
const docBetaFile = path.join(REPO_ROOT, "docs", "mobile-internal-beta.md");
if (existsSync(docBetaFile)) {
  mobileFiles.push(docBetaFile);
}

for (const file of mobileFiles) {
  const ext = path.extname(file).toLowerCase();
  assert.ok(
    !FORBIDDEN_BINARY_SECRET_EXTENSIONS.has(ext),
    `Forbidden signing credential file committed: ${path.relative(REPO_ROOT, file)}`,
  );
}

const textFiles = mobileFiles.filter(isInspectableTextFile);
const secretFindings = [];
const hardcodedTeamIdFindings = [];

for (const file of textFiles) {
  const rel = path.relative(REPO_ROOT, file).replaceAll("\\", "/");
  const content = await readFile(file, "utf8");

  for (const secretPattern of FORBIDDEN_SECRET_PATTERNS) {
    if (secretPattern.test(content)) {
      secretFindings.push(rel);
    }
  }
  if (rel.endsWith(".plist") && /<key>teamID<\/key>\s*<string>[A-Z0-9]{10}<\/string>/.test(content)) {
    hardcodedTeamIdFindings.push(rel);
  }
}

assert.deepEqual(secretFindings, [], `Secret patterns detected: ${secretFindings.join(", ")}`);
assert.deepEqual(hardcodedTeamIdFindings, [], `Hardcoded Apple teamID in plist: ${hardcodedTeamIdFindings.join(", ")}`);

// 2. Ensure www/ stays pure lightweight neutral cloud guide shell (no cross-origin www/app bundle)
assert.equal(existsSync(path.join(MOBILE_ROOT, "www", "app")), false, "Prohibited cross-origin www/app bundle present");
assert.equal(existsSync(path.join(MOBILE_ROOT, "www", "bridge-autoload.js")), false, "Obsolete bridge-autoload.js present");
assert.equal(existsSync(path.join(MOBILE_ROOT, "ios", "ExportOptions-TestFlight.plist")), false, "ExportOptions plist must be generated dynamically at build time");

// 3. Verify capacitor.config.json (and any synced native copies) never configure remote server.url
const capConfigCandidates = [
  path.join(MOBILE_ROOT, "capacitor.config.json"),
  path.join(MOBILE_ROOT, "ios", "App", "App", "capacitor.config.json"),
  path.join(MOBILE_ROOT, "android", "app", "src", "main", "assets", "capacitor.config.json"),
];
let checkedCapConfigs = 0;
for (const configPath of capConfigCandidates) {
  if (!existsSync(configPath)) continue;
  checkedCapConfigs += 1;
  const cfg = JSON.parse(await readFile(configPath, "utf8"));
  assert.equal(cfg.appId, "com.bizhub.bos.mobile");
  assert.equal(cfg.appName, "BizHub BOS");
  assert.equal(cfg.webDir, "www");
  assert.equal(cfg.server?.url, undefined, `Prohibited remote server.url in ${configPath}`);
  assert.notEqual(
    cfg.plugins?.CapacitorHttp?.enabled,
    true,
    `Prohibited CapacitorHttp.enabled === true in ${configPath}`,
  );
  assert.notEqual(
    cfg.plugins?.CapacitorCookies?.enabled,
    true,
    `Prohibited CapacitorCookies.enabled === true in ${configPath}`,
  );
  assert.equal(Boolean(cfg.plugins?.CapacitorHttp?.enabled), false);
  assert.equal(Boolean(cfg.plugins?.CapacitorCookies?.enabled), false);
}
assert.ok(checkedCapConfigs >= 1, "capacitor.config.json missing");

// 4. Verify Ed25519 trust store & account directory match desktop/config/ byte-for-byte in key fingerprint
const desktopTrust = JSON.parse(
  await readFile(path.join(REPO_ROOT, "desktop", "config", "trusted-connection-keys.json"), "utf8"),
);
const mobileTrust = JSON.parse(
  await readFile(path.join(MOBILE_ROOT, "config", "trusted-connection-keys.json"), "utf8"),
);
const wwwTrust = JSON.parse(
  await readFile(path.join(MOBILE_ROOT, "www", "config", "trusted-connection-keys.json"), "utf8"),
);
assert.deepEqual(mobileTrust, desktopTrust);
assert.deepEqual(wwwTrust, desktopTrust);

const desktopKey = desktopTrust.keys[0];
assert.equal(desktopKey.key_id, "bizhub-workspace-2026-08");
assert.equal(desktopKey.algorithm, "Ed25519");
const expectedDerFp = createHash("sha256")
  .update(createPublicKey(desktopKey.public_key_pem).export({ format: "der", type: "spki" }))
  .digest("hex");
const mobileComputedFp = await signerFingerprint(mobileTrust, desktopKey.key_id);
assert.equal(mobileComputedFp, expectedDerFp);

const desktopDirectory = JSON.parse(
  await readFile(path.join(REPO_ROOT, "desktop", "config", "account-directory.json"), "utf8"),
);
const mobileDirectory = JSON.parse(
  await readFile(path.join(MOBILE_ROOT, "config", "account-directory.json"), "utf8"),
);
assert.deepEqual(mobileDirectory, desktopDirectory);

// 5. Verify native project metadata, dynamic signing, SceneDelegate controller, and permissions
const iosInfoPlist = await readFile(path.join(MOBILE_ROOT, "ios", "App", "App", "Info.plist"), "utf8");
assert.ok(iosInfoPlist.includes("<key>NSMicrophoneUsageDescription</key>"));
assert.ok(iosInfoPlist.includes("用于按住说话实时语音查询经营数据与回复工作待办"));
assert.ok(!iosInfoPlist.includes("NSFaceIDUsageDescription"), "Unused NSFaceIDUsageDescription must not be declared");

const iosSceneDelegate = await readFile(path.join(MOBILE_ROOT, "ios", "App", "App", "SceneDelegate.swift"), "utf8");
assert.ok(iosSceneDelegate.includes("BizHubBridgeViewController"), "SceneDelegate must retain/instantiate BizHubBridgeViewController");
assert.ok(!iosSceneDelegate.includes("CAPBridgeViewController()"), "SceneDelegate must not overwrite rootViewController with plain CAPBridgeViewController()");

const iosBridgeVc = await readFile(
  path.join(MOBILE_ROOT, "ios", "App", "App", "BizHubBridgeViewController.swift"),
  "utf8",
);
assert.ok(
  !iosBridgeVc.includes("userContentController.addUserScript(coreScript)"),
  "BizHubBridgeViewController must never inject raw unguarded capacitorCoreUserScripts",
);
assert.ok(
  iosBridgeVc.includes("BizHubLocalOnlyScriptMessageProxy"),
  "BizHubBridgeViewController must guard Capacitor 'bridge' message handler with BizHubLocalOnlyScriptMessageProxy",
);

const iosPbxproj = await readFile(
  path.join(MOBILE_ROOT, "ios", "App", "App.xcodeproj", "project.pbxproj"),
  "utf8",
);
assert.ok(iosPbxproj.includes('DEVELOPMENT_TEAM = "$(BIZHUB_APPLE_TEAM_ID)";'));
assert.ok(!/DevelopmentTeam\s*=\s*[A-Z0-9]{10}\s*;/.test(iosPbxproj), "Hardcoded DevelopmentTeam in TargetAttributes");
assert.ok(!/DEVELOPMENT_TEAM\s*=\s*"?[A-Z0-9]{10}"?\s*;/.test(iosPbxproj), "Hardcoded DEVELOPMENT_TEAM in buildSettings");
assert.ok(iosPbxproj.includes("PRODUCT_BUNDLE_IDENTIFIER = com.bizhub.bos.mobile;"));
assert.ok(iosPbxproj.includes("BizHubNativePlugin.swift"));

// Ensure always-on mount `voiceWarmup` is removed across all native plugins
for (const nativePluginRel of [
  ["ios", "App", "App", "BizHubNativePlugin.swift"],
  ["ios", "App", "App", "BizHubBridgeViewController.swift"],
  ["android", "app", "src", "main", "java", "com", "bizhub", "bos", "mobile", "BizHubNativePlugin.kt"],
  ["android", "app", "src", "main", "java", "com", "bizhub", "bos", "mobile", "MainActivity.kt"],
  ["harmonyos-next", "entry", "src", "main", "ets", "bridge", "BizHubHarmonyBridge.ets"],
  ["harmonyos-next", "entry", "src", "main", "ets", "pages", "Index.ets"],
]) {
  const source = await readFile(path.join(MOBILE_ROOT, ...nativePluginRel), "utf8");
  assert.ok(!source.includes("voiceWarmup"), `Always-on mount voiceWarmup must not exist in ${nativePluginRel.join("/")}`);
}

const androidManifest = await readFile(
  path.join(MOBILE_ROOT, "android", "app", "src", "main", "AndroidManifest.xml"),
  "utf8",
);
assert.ok(androidManifest.includes("android.permission.RECORD_AUDIO"));
assert.ok(androidManifest.includes('android:usesCleartextTraffic="false"'));

const harmonyAppJson = await readFile(
  path.join(MOBILE_ROOT, "harmonyos-next", "AppScope", "app.json5"),
  "utf8",
);
assert.ok(harmonyAppJson.includes('"bundleName": "com.bizhub.bos.mobile"'));
const harmonyModuleJson = await readFile(
  path.join(MOBILE_ROOT, "harmonyos-next", "entry", "src", "main", "module.json5"),
  "utf8",
);
assert.ok(harmonyModuleJson.includes("ohos.permission.MICROPHONE"));

// 6. Execute full mobile unit test suite unless --skip-tests is passed
if (!process.argv.includes("--skip-tests")) {
  const testRun = spawnSync(process.execPath, [path.join(SCRIPT_DIR, "run-tests.mjs")], {
    cwd: MOBILE_ROOT,
    stdio: "inherit",
  });
  assert.equal(testRun.status, 0, "Mobile unit tests failed");
}

process.stdout.write(`${JSON.stringify({
  status: "ok",
  scanned_files: textFiles.length,
  checked_capacitor_configs: checkedCapConfigs,
  ed25519_key_id: desktopKey.key_id,
  ed25519_spki_sha256: mobileComputedFp,
  secrets: 0,
})}\n`);
