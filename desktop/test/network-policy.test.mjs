import assert from "node:assert/strict";
import { createRequire } from "node:module";
import test from "node:test";

const require = createRequire(import.meta.url);
const {
  isOwnAppInternalUrl,
  ownSiteExternalUrl,
  remoteRequestAllowed,
} = require("../electron/network-policy.cjs");

test("new-window links keep signed app routes in the workspace and open backend and download links externally", () => {
  const own = ["https://tenant.example.com"];
  for (const path of ["/", "/app", "/app/growth", "/app/entry", "/app/inventory", "/app/messages/attention?tab=duty", "/ext/reports#today"]) {
    const url = own[0] + path;
    assert.equal(isOwnAppInternalUrl(url, own), true, url);
    assert.equal(ownSiteExternalUrl(url, own), null, url);
  }
  for (const url of [
    "https://tenant.example.com/desk",
    "https://tenant.example.com/desk/Customer",
    "https://bos.tenant.example.com/desk/Customer",
    "https://tenant.example.com/files/report.pdf",
    "https://tenant.example.com/application",
    "https://qilinshuzhi.com/download",
    "https://www.qilinshuzhi.com/download",
    "https://testflight.apple.com/join/example",
  ]) {
    assert.equal(isOwnAppInternalUrl(url, own), false, url);
    assert.equal(ownSiteExternalUrl(url, own), url, url);
  }
  for (const url of [
    "https://bos.tenant.example.com/app/sales-invoice/X",
    "https://tenant.example.com:8443/app",
    "https://evil.example/app",
    "http://tenant.example.com/app",
    "https://user:pass@tenant.example.com/app",
    "blob:https://tenant.example.com/app",
    "not a url",
  ]) {
    assert.equal(isOwnAppInternalUrl(url, own), false, url);
    assert.equal(ownSiteExternalUrl(url, own), null, url);
  }
  assert.equal(ownSiteExternalUrl("http://qilinshuzhi.com/download", own), null);
  assert.equal(ownSiteExternalUrl("https://qilinshuzhi.com:8443/download", own), null);
  assert.equal(ownSiteExternalUrl("https://qilinshuzhi.com.evil.example/download", own), null);
  assert.equal(ownSiteExternalUrl("https://evil.qilinshuzhi.com/download", own), null);
  assert.equal(ownSiteExternalUrl("https://testflight.apple.com.evil.example/join/x", own), null);
  assert.equal(ownSiteExternalUrl("https://user:pass@qilinshuzhi.com/download", own), null);
  assert.equal(ownSiteExternalUrl("https://tenant.example.com.evil.example/", own), null);
  assert.equal(ownSiteExternalUrl("https://nottenant.example.com/", own), null);
  assert.equal(ownSiteExternalUrl("http://bos.tenant.example.com/app", own), null);
  assert.equal(ownSiteExternalUrl("https://user:pass@bos.tenant.example.com/app", own), null);
  assert.equal(ownSiteExternalUrl("file:///etc/passwd", own), null);
  assert.equal(ownSiteExternalUrl("javascript:alert(1)", own), null);
  assert.equal(ownSiteExternalUrl("https://bos.tenant.example.com/", "not-a-list"), null);
});

const allowed = ["https://workspace.example", "https://api.example"];

test("allows only signed HTTPS origins and their secure websocket origin", () => {
  assert.equal(remoteRequestAllowed("https://workspace.example/app", allowed), true);
  assert.equal(remoteRequestAllowed("https://api.example/v1/health", allowed), true);
  assert.equal(remoteRequestAllowed("wss://api.example/events", allowed), true);
  assert.equal(remoteRequestAllowed("https://cdn.example/app.js", allowed), false);
  assert.equal(remoteRequestAllowed("ws://api.example/events", allowed), false);
  assert.equal(remoteRequestAllowed("http://workspace.example/app", allowed), false);
});

test("allows inert data URLs and bounded blob URLs but rejects privileged schemes", () => {
  assert.equal(remoteRequestAllowed("data:image/png;base64,AA==", allowed), true);
  assert.equal(remoteRequestAllowed("blob:https://workspace.example/id", allowed), true);
  assert.equal(remoteRequestAllowed("blob:https://other.example/id", allowed), false);
  assert.equal(remoteRequestAllowed("file:///tmp/private", allowed), false);
  assert.equal(remoteRequestAllowed("javascript:alert(1)", allowed), false);
  assert.equal(remoteRequestAllowed("not a url", allowed), false);
});
