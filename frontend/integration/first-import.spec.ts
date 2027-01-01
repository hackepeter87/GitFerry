import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Page, type Locator } from "@playwright/test";
import { readFileSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";

import { inventoryPollAttempt } from "./inventory-poll";

const archive = process.env.GITFERRY_INTEGRATION_ARCHIVE;
const evidencePath = process.env.GITFERRY_INTEGRATION_EVIDENCE;
const sourceDownload = process.env.GITFERRY_INTEGRATION_SOURCE_DOWNLOAD;
let secureSessionChecked = false;
let keyboardInteractions = 0;

async function tabTo(page: Page, control: Locator): Promise<void> {
  await expect(control).toBeVisible();
  await expect(control).toBeEnabled();
  for (let count = 0; count < 240; count++) {
    await page.keyboard.press("Tab");
    if (await control.evaluate((element) => element === document.activeElement)) {
      expect(await control.evaluate((element) => element.matches(":focus-visible") && parseFloat(getComputedStyle(element).outlineWidth) > 0)).toBe(true);
      keyboardInteractions++;
      return;
    }
  }
  throw new Error("Control is not reachable by bounded keyboard navigation");
}
async function activate(page: Page, control: Locator): Promise<void> {
  await tabTo(page, control);
  await page.keyboard.press("Enter");
}
async function enter(page: Page, control: Locator, value: string): Promise<void> {
  await tabTo(page, control);
  await page.keyboard.press("ControlOrMeta+A");
  await page.keyboard.insertText(value);
}
async function choose(page: Page, control: Locator, value: string): Promise<void> {
  const optionIndex = () => control.locator("option").evaluateAll((options, selected) => options.filter((option) => !(option as HTMLOptionElement).disabled).findIndex((option) => (option as HTMLOptionElement).value === selected), value);
  await expect.poll(optionIndex).toBeGreaterThanOrEqual(0);
  await tabTo(page, control);
  const optionCount = await control.locator("option").count();
  const label = await control.locator("option").evaluateAll((options, selected) => options.find((option) => (option as HTMLOptionElement).value === selected)?.textContent?.trim() ?? "", value);
  expect(label.length).toBeGreaterThan(0);
  // Native popup arrows are platform-dependent in Chromium. Printable type-ahead
  // cycles same-initial options on macOS and Linux; verify the actual value.
  for (let step = 0; step <= optionCount && await control.inputValue() !== value; step++) {
    await expect(control).toBeEnabled();
    if (!(await control.evaluate((element) => element === document.activeElement))) await tabTo(page, control);
    await page.keyboard.type(label[0]);
  }
  await page.keyboard.press("Tab");
  await expect(control).toHaveValue(value);
}
async function check(page: Page, control: Locator): Promise<void> {
  await tabTo(page, control);
  if (!(await control.isChecked())) await page.keyboard.press("Space");
  await expect(control).toBeChecked();
}

async function checkReturnDesktop(page: Page): Promise<void> {
  const original = page.viewportSize();
  for (const viewport of [{ width: 1024, height: 768 }, { width: 1440, height: 900 }]) {
    await page.setViewportSize(viewport);
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(viewport.width);
    expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  }
  if (original) await page.setViewportSize(original);
}

function record(value: Record<string, unknown> & { status?: never }): void {
  if (!evidencePath) throw new Error("browser evidence path is required");
  writeFileSync(evidencePath, JSON.stringify({ ...value, status: "passed", secure_session: secureSessionChecked, keyboard_interactions: keyboardInteractions }));
}

async function login(page: Page): Promise<void> {
  expect((await page.request.get("/api/v1/plans")).status()).toBe(401);
  await page.goto("/");
  await enter(page, page.getByLabel("Username"), "synthetic.admin");
  await enter(page, page.getByLabel("Password", { exact: true }), "synthetic integration passphrase");
  await activate(page, page.getByRole("button", { name: "Sign in", exact: true }));
  await expect(page.getByRole("heading", { name: "Administration", exact: true })).toBeVisible();
  const cookies = await page.context().cookies();
  const session = cookies.find((cookie) => cookie.name === "__Host-gitferry_session");
  expect(session).toMatchObject({ secure: true, httpOnly: true, sameSite: "Strict", path: "/" });
  expect(await page.evaluate(async () => (await fetch("/api/v1/auth/logout", {
    method: "POST", headers: { "content-type": "application/json" }, body: "{}",
  })).status)).toBe(403);
  secureSessionChecked = true;
}
async function intake(page: Page): Promise<import("@playwright/test").Locator> {
  await activate(page, page.locator(".package-row").first());
  const panel = page.locator(".package-admission-panel");
  await choose(page, panel.getByLabel("Locally approved target"), "target");
  await activate(page, panel.getByRole("button", { name: "Load prerequisites" }));
  await expect(panel.getByRole("heading", { name: "Sender proposal" })).toBeVisible();
  return panel;
}

async function approvePackageTarget(page: Page): Promise<void> {
  // A portable, non-secret target configuration is imported via the normal UI.
  // Its locally known installation key matches the source's explicitly selected recipient.
  const configuration = { format: "gitferry-connections", version: 1, profiles: [{
    instance_key: "target", display_name: "Gitea target", base_url: "https://localhost:34443",
    installation_marker: "target-export-install", credential_ref: "gitferry-admin", ca_ref: "trusted.pem",
  }] };
  await page.locator(".connections-panel input[type=file]").setInputFiles({
    name: "synthetic-target.json", mimeType: "application/json", buffer: Buffer.from(JSON.stringify(configuration)),
  });
  const card = page.locator(".connection-card", { hasText: "Gitea target" });
  await expect(card).toContainText("Approval pending");
  page.once("dialog", (dialog) => dialog.accept());
  await activate(page, card.getByRole("button", { name: "Test connection" }));
  await expect(card.locator(".state")).toHaveText("Approved");
}

test("phase1 receives the actual source archive without admitting identities", async ({ page }) => {
  if (!archive) throw new Error("actual archive is required");
  await login(page);
  await approvePackageTarget(page);
  await page.getByLabel("Package archive (.zip)").setInputFiles(archive);
  await activate(page, page.getByRole("button", { name: "Send package" }));
  await expect(page.locator(".package-row .package-status")).toHaveText("Ready for review", { timeout: 30_000 });
  await expect(page.locator(".package-row")).toHaveCount(1);
  const uploadId = (await page.locator(".package-row strong").innerText()).trim();
  expect(uploadId).toMatch(/^upload-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/);
  record({ uploaded: true, upload_id: uploadId });
});

test("cancel-upload requests a durable stop after receipt of the actual archive", async ({ page }) => {
  if (!archive) throw new Error("actual archive is required");
  await login(page);
  await approvePackageTarget(page);
  await page.getByLabel("Package archive (.zip)").setInputFiles(archive);
  const completed = page.waitForResponse((response) =>
    response.request().method() === "PUT" && /\/api\/v1\/package-uploads\/[^/]+$/.test(new URL(response.url()).pathname));
  await activate(page, page.getByRole("button", { name: "Send package" }));
  let receipt: { upload_id: string; archive_sha256: string | null } | undefined;
  await expect.poll(async () => {
    const response = await page.request.get("/api/v1/package-uploads");
    expect(response.ok()).toBeTruthy();
    const uploads = await response.json();
    expect(uploads.length).toBeLessThanOrEqual(1);
    receipt = uploads[0];
    return receipt?.archive_sha256;
  }).toMatch(/^[a-f0-9]{64}$/);
  if (!receipt) throw new Error("durable upload receipt not found");
  const cancelResponse = page.waitForResponse((response) =>
    response.request().method() === "POST" && new URL(response.url()).pathname.endsWith(`/package-uploads/${receipt?.upload_id}/cancel`));
  await activate(page, page.getByRole("button", { name: "Cancel upload", exact: true }));
  const stop = await cancelResponse;
  expect(stop.ok()).toBeTruthy();
  expect(await stop.json()).toMatchObject({
    upload_id: receipt.upload_id, archive_sha256: receipt.archive_sha256, error_code: "upload-cancelled",
  });
  const put = await completed;
  expect([200, 409]).toContain(put.status());
  record({ upload_id: receipt.upload_id, archive_sha256: receipt.archive_sha256 });
});

test("resume-upload resumes the same archive after restart without another PUT", async ({ page }) => {
  await login(page);
  const row = page.locator(".package-row");
  await expect(row).toHaveCount(1);
  await expect(row.locator(".package-status")).toHaveText("Cancelled");
  const uploadId = (await row.locator("strong").innerText()).trim();
  await activate(page, row);
  const additionalPuts: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "PUT" && new URL(request.url()).pathname.startsWith("/api/v1/package-uploads/")) {
      additionalPuts.push(request.method());
    }
  });
  const resumed = page.waitForResponse((response) =>
    response.request().method() === "POST" && new URL(response.url()).pathname.endsWith(`/package-uploads/${uploadId}/resume`));
  await activate(page, page.getByRole("button", { name: /^(Restart|Resume) validation$/ }));
  const response = await resumed;
  expect(response.ok()).toBeTruthy();
  const receipt = await response.json();
  expect(receipt.upload_id).toBe(uploadId);
  await expect(row.locator(".package-status")).toHaveText("Ready for review", { timeout: 30_000 });
  await expect(row).toHaveCount(1);
  expect(additionalPuts).toEqual([]);
  record({ uploaded: true, upload_id: uploadId, archive_sha256: receipt.archive_sha256, additional_puts: 0 });
});

test("crash-upload-start resumes the same receipt and records no new archive PUT", async ({ page }) => {
  await login(page);
  const row = page.locator(".package-row");
  await expect(row).toHaveCount(1);
  const uploadId = (await row.locator("strong").innerText()).trim();
  await activate(page, row);
  const puts: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "PUT" && new URL(request.url()).pathname.startsWith("/api/v1/package-uploads/")) puts.push(request.method());
  });
  const receipt = await (await page.request.get(`/api/v1/package-uploads/${uploadId}`)).json();
  const resumed = page.waitForRequest((request) => request.method() === "POST" && new URL(request.url()).pathname.endsWith(`/package-uploads/${uploadId}/resume`));
  await activate(page, page.getByRole("button", { name: /^(Restart|Resume) validation$/ }));
  await resumed;
  expect(receipt.upload_id).toBe(uploadId);
  expect(puts).toEqual([]);
  record({ upload_id: uploadId, archive_sha256: receipt.archive_sha256, additional_puts: puts.length });
});

test("crash-upload-recover completes the same archive receipt after restart", async ({ page }) => {
  await login(page);
  const uploadId = process.env.GITFERRY_INTEGRATION_UPLOAD_ID;
  if (!uploadId) throw new Error("interrupted upload ID is required");
  const row = page.locator(".package-row").filter({ hasText: uploadId });
  await expect(row).toHaveCount(1);
  await activate(page, row);
  const puts: string[] = [];
  page.on("request", (request) => {
    if (request.method() === "PUT" && new URL(request.url()).pathname.startsWith("/api/v1/package-uploads/")) puts.push(request.method());
  });
  const resumed = page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname.endsWith(`/package-uploads/${uploadId}/resume`));
  await activate(page, page.getByRole("button", { name: /^(Restart|Resume) validation$/ }));
  const response = await resumed;
  expect(response.ok()).toBeTruthy();
  await expect(row.locator(".package-status")).toHaveText("Ready for review", { timeout: 60_000 });
  const receipt = await (await page.request.get(`/api/v1/package-uploads/${uploadId}`)).json();
  expect(puts).toEqual([]);
  record({ uploaded: true, upload_id: uploadId, archive_sha256: receipt.archive_sha256, status_after: receipt.status, additional_puts: puts.length });
});

async function selectExportScope(page: Page): Promise<void> {
  await choose(page, page.getByLabel("Source connection"), "source");
  await expect(page.getByLabel("Organization", { exact: true })).toBeVisible();
  await choose(page, page.getByLabel("Organization", { exact: true }), "source-export-lab");
  for (const name of ["source-export-lab/selected", "source-export-lab/selected-extra"]) {
    const repository = page.locator(".browse-grid label").filter({ has: page.locator("span", { hasText: new RegExp(`^${name}$`) }) }).getByRole("checkbox");
    await expect(repository).toBeVisible();
    await check(page, repository);
  }
  await choose(page, page.getByLabel("Recipient registration"), "target");
  await check(page, page.getByLabel("Include membership records"));
  await check(page, page.getByLabel("Include Git LFS objects"));
  await check(page, page.getByLabel("Include native wiki history"));
  await check(page, page.getByLabel("Include labels and issue label assignments"));
  await check(page, page.getByLabel("Include releases and release assets"));
  await check(page, page.getByLabel("Include issue and comment attachments"));
}

test("cancel-inventory-start queues the selected inventory", async ({ page }) => {
  await login(page);
  await selectExportScope(page);
  const inventoryQueuedResponse = page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname === "/api/v1/inventories");
  await activate(page, page.getByRole("button", { name: "Inspect selected content" }));
  const inventoryQueued = await inventoryQueuedResponse;
  expect(inventoryQueued.ok()).toBeTruthy();
  const inventoryId = (await inventoryQueued.json()).inventory_id;
  record({ inventory_id: inventoryId });
});

test("crash-inventory-start leaves one durable selected inventory", async ({ page }) => {
  await login(page);
  await selectExportScope(page);
  const queued = page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname === "/api/v1/inventories");
  await activate(page, page.getByRole("button", { name: "Inspect selected content" }));
  const response = await queued;
  expect(response.ok()).toBeTruthy();
  const inventoryId = (await response.json()).inventory_id as string;
  record({ inventory_id: inventoryId });
});

test("crash-inventory-recover observes the same inventory after restart", async ({ page }) => {
  await login(page);
  const id = process.env.GITFERRY_INTEGRATION_INVENTORY_ID;
  if (!id) throw new Error("interrupted inventory ID is required");
  let state: Record<string, unknown> = {};
  await expect.poll(async () => {
    state = await (await page.request.get(`/api/v1/inventories/${id}`)).json();
    return state.status;
  }, { timeout: 120_000, intervals: [1000, 2000, 5000] }).toBe("ready");
  const events = state.events as Array<{ action: string }>;
  expect(events.map((event) => event.action)).toContain("recovered");
  record({ inventory_id: id, events: events.map((event) => event.action) });
});

test("cancel-inventory-apply stops a running inventory", async ({ page }) => {
  await login(page);
  await choose(page, page.getByLabel("Source connection"), "source");
  const row = page.locator(".inventory-row");
  await expect(row).toHaveCount(1);
  const id = (await row.locator("strong").innerText()).trim();
  await activate(page, row);
  await activate(page, page.getByRole("button", { name: "Cancel inventory" }));
  await expect(row.locator(".inventory-status")).toHaveText("Cancelled");
  const current = await (await page.request.get(`/api/v1/inventories/${id}`)).json();
  expect(current).toMatchObject({ status: "cancelled", cancel_requested: true, document: null });
  record({ inventory_id: id, status_after_cancel: current.status });
});

test("cancel-export-start resumes inventory and queues its export", async ({ page }) => {
  await login(page);
  await selectExportScope(page);
  const inventory = page.locator(".inventory-row");
  await expect(inventory).toHaveCount(1);
  await expect(inventory.locator(".inventory-status")).toHaveText("Cancelled");
  const inventoryId = (await inventory.locator("strong").innerText()).trim();
  await activate(page, inventory);
  await activate(page, page.getByRole("button", { name: "Resume inventory" }));
  let inventoryState: Record<string, unknown> = {};
  await expect.poll(async () => {
    const attempt = await inventoryPollAttempt<Record<string, unknown>>(
      async () => (await page.request.get(`/api/v1/inventories/${inventoryId}`)).json(),
    );
    // The isolated browser ingress creates a bounded forwarding process per
    // connection. A lost forwarding connection is retryable inside this
    // already bounded poll; application responses and the final state are not.
    if (attempt.kind === "transport-retry") return attempt.kind;
    inventoryState = attempt.value;
    return inventoryState.status;
  }, { timeout: 120_000, intervals: [1000, 2000, 5000] }).toMatch(/^(ready|blocked|failed)$/);
  if (evidencePath) writeFileSync(`${evidencePath}.inventory.json`, JSON.stringify(inventoryState));
  expect(inventoryState.status, JSON.stringify(inventoryState.summary ?? inventoryState.error_code)).toBe("ready");
  await expect(page.getByRole("button", { name: "Use this inventory" })).toBeEnabled();
  await activate(page, page.getByRole("button", { name: "Use this inventory" }));
  const queuedResponse = page.waitForResponse((response) => response.request().method() === "POST" && new URL(response.url()).pathname === "/api/v1/exports");
  await activate(page, page.getByRole("button", { name: "Create and queue export" }));
  const queued = await queuedResponse;
  expect(queued.ok()).toBeTruthy();
  const queuedJob = await queued.json();
  expect(queuedJob.request.version).toBe(4);
  expect(queuedJob.request.include_labels).toBe(true);
  expect(queuedJob.request.include_lfs).toBe(true);
  expect(queuedJob.request.include_wiki).toBe(true);
  expect(queuedJob.request.inventory_digest).toMatch(/^[0-9a-f]{64}$/);
  record({ inventory_reviewed: true, inventory_request_version: queuedJob.request.version,
    inventory_id: queuedJob.request.inventory_id, inventory_digest: queuedJob.request.inventory_digest,
    queue_status: queuedJob.status, export_id: queuedJob.export_id });
});

test("cancel-export-apply stops after durable capture and before ZIP publication", async ({ page }) => {
  await login(page);
  const row = page.locator(".export-list li");
  await expect(row).toHaveCount(1);
  await activate(page, row.getByRole("button", { name: "Cancel export" }));
  await expect(row.locator(".export-status")).toHaveText("cancelled");
  await expect(row.getByRole("link", { name: "Download archive" })).toHaveCount(0);
  record({ status_after_cancel: "cancelled" });
});

test("crash-export-start resumes the existing captured export", async ({ page }) => {
  await login(page);
  const row = page.locator(".export-list li");
  await expect(row).toHaveCount(1);
  const id = (await row.locator("strong").innerText()).trim();
  await activate(page, row.getByRole("button", { name: "Resume this export" }));
  record({ export_id: id });
});

test("crash-export-recover delivers the same export after restart", async ({ page }) => {
  await login(page);
  const id = process.env.GITFERRY_INTEGRATION_EXPORT_ID;
  if (!id) throw new Error("interrupted export ID is required");
  const row = page.locator(".export-list li").filter({ hasText: id });
  await expect(row).toHaveCount(1);
  await expect(row.locator(".export-status")).toHaveText("ready", { timeout: 60_000 });
  const downloadPromise = page.waitForEvent("download");
  const downloadResponsePromise = page.waitForResponse((response) => response.url().includes(`/api/v1/exports/${id}/download`));
  await activate(page, row.getByRole("link", { name: "Download archive" }));
  const download = await downloadPromise;
  const downloadResponse = await downloadResponsePromise;
  if (!sourceDownload) throw new Error("source download path is required");
  await download.saveAs(sourceDownload);
  const delivery = await (await page.request.get(`/api/v1/exports/${id}`)).json();
  const downloadedSha256 = createHash("sha256").update(readFileSync(sourceDownload)).digest("hex");
  record({ export_id: id, downloaded: true, capture_status: delivery.capture_status,
    status_after: delivery.status, package_digest: delivery.package_digest,
    archive_sha256: downloadResponse.headers()["x-archive-sha256"],
    downloaded_sha256: downloadedSha256 });
});

test("phase0 resumes the same export after restart and downloads the archive", async ({ page }) => {
  if (!sourceDownload) throw new Error("source download path is required");
  await login(page);
  const row = page.locator(".export-list li");
  await expect(row).toHaveCount(1);
  if (await row.locator(".export-status").innerText() === "cancelled") {
    const queued = page.waitForResponse((response) =>
      response.request().method() === "POST" && /^\/api\/v1\/exports\/[^/]+\/queue$/.test(new URL(response.url()).pathname));
    await activate(page, row.getByRole("button", { name: "Resume this export" }));
    const response = await queued;
    expect(response.ok()).toBeTruthy();
    expect((await response.json()).export_id).toBe((await row.locator("strong").innerText()).trim());
  }
  await expect(row.locator(".export-status")).toHaveText("ready", { timeout: 60_000 });
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  const downloadPromise = page.waitForEvent("download");
  const responsePromise = page.waitForResponse((response) => response.url().includes("/api/v1/exports/") && response.url().endsWith("/download"));
  await activate(page, row.getByRole("link", { name: "Download archive" }));
  const download = await downloadPromise;
  const downloadResponse = await responsePromise;
  await download.saveAs(sourceDownload);
  const delivery = await (await page.request.get(`/api/v1/exports/${(await row.locator("strong").innerText()).trim()}`)).json();
  record({ inventory_reviewed: true, inventory_request_version: delivery.request.version,
    inventory_id: delivery.request.inventory_id, inventory_digest: delivery.request.inventory_digest,
    source_capture: true, selected_repository: "source-export-lab/selected", downloaded: true,
    queue_status: delivery.status, export_id: delivery.export_id, download_header_sha256: downloadResponse.headers()["x-archive-sha256"],
    download_header_bytes: Number(downloadResponse.headers()["content-length"]) });
});

type PlanPreparationOptions = { structureOnly?: boolean; identityAdmin?: boolean };

async function bindThroughIdentityAdmin(page: Page, panel: Locator): Promise<void> {
  const claims = await panel.locator(".identity-row").evaluateAll((rows) => rows.map((row) => ({
    login: row.querySelector("strong")?.textContent?.trim() ?? "",
    roles: row.querySelector("p")?.textContent?.match(/roles: ([^\n]+)/)?.[1]?.split(", ").map((item) => item.trim()) ?? [],
    externalId: row.querySelector("p")?.textContent?.match(/external ID: ([^ ]+)/)?.[1] ?? "",
    ouPath: row.querySelector("p")?.textContent?.match(/OU: ([^·]+)/)?.[1]?.trim() ?? "",
    realm: row.querySelector("p")?.textContent?.match(/· ([^·]+) · external ID:/)?.[1]?.trim() ?? "",
  })).filter((claim) => claim.login));
  if (!claims.length) throw new Error("package did not expose identity claims for explicit binding");
  const identity = page.locator(".identity-panel");
  await activate(page, identity.getByRole("button", { name: "Manage identities" }));
  await expect(identity.getByLabel("Approved target instance")).toBeVisible();
  await choose(page, identity.getByLabel("Approved target instance"), "target");
  for (const claim of claims) {
    const targetLogin = claim.login === "issue-author" ? "ldap-reader" : "ldap-writer";
    await enter(page, identity.getByLabel("Target login"), targetLogin);
    await enter(page, identity.getByLabel("Source login"), claim.login);
    await enter(page, identity.getByLabel("External ID"), claim.externalId);
    await enter(page, identity.getByLabel("OU path (optional)"), claim.ouPath);
    const realm = identity.getByLabel("Registered realm");
    await choose(page, realm, claim.realm);
    const directorySource = targetLogin === "ldap-writer" ? "synthetic-openldap-second" : "synthetic-openldap-simple";
    await choose(page, identity.getByLabel("Configured directory claim source"), directorySource);
    await enter(page, identity.getByLabel("Directory login"), "ldap-reader");
    await enter(page, identity.getByLabel("Expected Gitea auth source ID"), "");
    const credential = identity.getByLabel("Credential reference (optional)");
    await enter(page, credential, targetLogin);
    for (const [label, enabled] of [["Issue author", claim.roles.includes("author")], ["Comment author", claim.roles.includes("author")], ["Team member", claim.roles.includes("member")]] as const) {
      const checkbox = identity.getByLabel(label);
      if (enabled !== await checkbox.isChecked()) { await tabTo(page, checkbox); await page.keyboard.press("Space"); }
    }
    await activate(page, identity.getByRole("button", { name: "Check target account" }));
    await expect(identity.getByText(new RegExp(`Target account checked:.*${targetLogin}`))).toBeVisible();
    await activate(page, identity.getByRole("button", { name: "Submit for approval" }));
    const candidate = identity.locator(".identity-card", { hasText: `${claim.login} → ${targetLogin}` });
    await expect(candidate).toBeVisible();
    await activate(page, candidate.getByRole("button", { name: "Approve" }));
    await expect(candidate.getByText("approved", { exact: true })).toBeVisible();
  }
}

async function configureDirectory(page: Page): Promise<void> {
  const panel = page.locator(".directory-panel");
  await activate(page, panel.getByRole("button", { name: "Manage directories" }));
  const saveSource = async (sourceName: string, realm: string, base: string, newSettings: boolean): Promise<void> => {
    if (newSettings) await activate(page, panel.getByRole("button", { name: "New settings" }));
    await choose(page, panel.getByLabel("Approved target connection"), "target");
    await enter(page, panel.getByLabel("Source name"), sourceName);
    await choose(page, panel.getByLabel("Registered realm"), realm);
    await enter(page, panel.getByLabel("Directory host"), "openldap");
    await enter(page, panel.getByLabel("Directory port"), "636");
    await enter(page, panel.getByLabel("User DN template"), `uid=%s,${base}`);
    await enter(page, panel.getByLabel("User filter"), "(&(objectClass=posixAccount)(uid=%s)(!(employeeNumber=DISABLED)))");
    await enter(page, panel.getByLabel("CA secret reference"), "directory.pem");
    await check(page, panel.getByLabel("Enable claim lookup"));
    await enter(page, panel.getByLabel("Claim search base"), base);
    await enter(page, panel.getByLabel("Claim login attribute"), "uid");
    await enter(page, panel.getByLabel("Claim external ID attribute"), "employeeNumber");
    await enter(page, panel.getByLabel("Claim email attribute"), "mail");
    await enter(page, panel.getByLabel("Claim group search base"), "ou=Groups,dc=example,dc=invalid");
    await enter(page, panel.getByLabel("Claim group member attribute"), "member");
    await activate(page, panel.getByRole("button", { name: "Save reviewed settings" }));
    await expect(panel).toContainText("Directory settings reviewed and saved locally.");
  };
  await saveSource("synthetic-openldap-simple", "SYNTHETIC-OPENLDAP", "ou=People,dc=example,dc=invalid", false);
  await saveSource("synthetic-openldap-second", "SYNTHETIC-OPENLDAP-B", "ou=People-B,dc=example,dc=invalid", true);
}

async function registerDirectoryRealm(page: Page): Promise<void> {
  const identity = page.locator(".identity-panel");
  await activate(page, identity.getByRole("button", { name: "Manage identities" }));
  for (const [key, name, marker] of [["SYNTHETIC-OPENLDAP", "Synthetic OpenLDAP", "synthetic-openldap-fixture"], ["SYNTHETIC-OPENLDAP-B", "Synthetic OpenLDAP B", "synthetic-openldap-fixture-b"]] as const) {
    await enter(page, identity.getByLabel("Realm key"), key);
    await enter(page, identity.getByLabel("Display name"), name);
    await enter(page, identity.getByLabel("External marker"), marker);
    await activate(page, identity.getByRole("button", { name: "Register realm" }));
    await expect(identity).toContainText("Identity realm registered.");
  }
}

async function prepareTargetPlan(page: Page, options: PlanPreparationOptions = {}): Promise<{ blocked: boolean; missing: string | null }> {
  await login(page);
  if (options.identityAdmin) {
    await registerDirectoryRealm(page);
    await configureDirectory(page);
  }
  let panel = await intake(page);
  if (await panel.getByRole("button", { name: "Confirm sender locally" }).isVisible()) {
  await enter(page, panel.getByLabel(/Local sender display name/), "Captured source");
  await enter(page, panel.getByLabel(/Local sender base URL/), "https://source.invalid");
  await activate(page, panel.getByRole("button", { name: "Confirm sender locally" }));
  await expect(panel.getByRole("button", { name: "Confirm sender locally" })).toHaveCount(0);
  }
  const realm = panel.locator(".mapping-row");
  if (await realm.getByRole("button", { name: "Confirm realm locally" }).isVisible()) {
  await expect(realm).toHaveCount(1);
  await enter(page, realm.getByLabel("Display name", { exact: true }), "Observed native source accounts");
  await enter(page, realm.getByLabel("External marker"), "locally-reviewed-source-realm");
  await activate(page, realm.getByRole("button", { name: "Confirm realm locally" }));
  await expect(realm.getByRole("button", { name: "Confirm realm locally" })).toHaveCount(0);

  }

  if (options.structureOnly) {
    const metadata = panel.getByLabel("Include metadata");
    if (await metadata.isChecked()) { await tabTo(page, metadata); await page.keyboard.press("Space"); }
  } else {
    await check(page, panel.getByLabel("Apply team/member changes"));
    await activate(page, panel.getByRole("button", { name: "Admit package locally" }));
    await activate(page, panel.getByRole("button", { name: "Review plan selection" }));
    await expect(panel.getByRole("heading", { name: "Plan review", exact: true })).toBeVisible();
    await expect(panel.locator(".coverage")).toContainText("Content inventory coverage");
  }
  let blocked = false;
  let missing: string | null = null;
  if (!options.structureOnly) {
    await expect(panel.getByRole("button", { name: "Prepare draft for Transfer plans" })).toBeDisabled();
    blocked = await panel.getByRole("button", { name: "Prepare draft for Transfer plans" }).isDisabled();
    missing = await panel.locator("dt", { hasText: "Missing bindings" }).locator("..").textContent();
    expect(missing).not.toBe("Missing bindingsNone");
  }

  if (options.identityAdmin) {
    await page.reload();
    panel = await intake(page);
    await bindThroughIdentityAdmin(page, panel);
    await page.reload();
    panel = await intake(page);
    for (const [name, targetLogin] of [["issue-author", "ldap-reader"], ["comment-author", "ldap-writer"]] as const) {
      const row = panel.locator(".identity-row").filter({ has: page.locator("strong", { hasText: new RegExp(`^${name}$`) }) });
      await expect(row).toContainText(`Already bound to ${targetLogin}`);
      await enter(page, row.getByLabel(/Author credential reference/), targetLogin);
    }
  } else if (!options.structureOnly) {
    // Immediate package-local binding remains covered for the collision preparation path.
    for (const name of ["issue-author", "comment-author"]) {
      const row = panel.locator(".identity-row").filter({ has: page.locator("strong", { hasText: new RegExp(`^${name}$`) }) });
      await expect(row).toHaveCount(1);
      await enter(page, row.getByLabel("Target login", { exact: true }), name);
      await enter(page, row.getByLabel(/Author credential reference/), name);
      await activate(page, row.getByRole("button", { name: "Check target account" }));
      await expect(row.getByRole("button", { name: "Confirm binding", exact: true })).toBeEnabled();
      await activate(page, row.getByRole("button", { name: "Confirm binding", exact: true }));
      await expect(row).toContainText(`Already bound to ${name}`);
    }
  }
  if (!options.structureOnly) {
    await check(page, panel.getByLabel("Include metadata"));
    await check(page, panel.getByLabel("Apply team/member changes"));
  }
  if (options.structureOnly) {
    await expect(panel.getByLabel("Include metadata")).not.toBeChecked();
    await expect(panel.getByLabel("Apply team/member changes")).not.toBeChecked();
  }
  await activate(page, panel.getByRole("button", { name: "Admit package locally" }));
  await activate(page, panel.getByRole("button", { name: "Review plan selection" }));
  await expect(panel.getByRole("button", { name: "Prepare draft for Transfer plans" })).toBeEnabled();
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  await activate(page, panel.getByRole("button", { name: "Prepare draft for Transfer plans" }));
  return { blocked, missing };
}

test("phase2 confirms local decisions and previews the real first import", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 });
  const { blocked, missing } = await prepareTargetPlan(page, { identityAdmin: true });
  const plans = page.locator(".plans-panel");
  await expect(plans.getByRole("button", { name: "Start reviewed plan" })).toBeDisabled();
  await activate(page, plans.getByRole("button", { name: "Request prerequisite preview" }));
  await expect(plans.locator(".preview-box dd").filter({ hasText: /^passed$/ })).toBeVisible({ timeout: 60_000 });
  await expect(plans.getByRole("button", { name: "Start reviewed plan" })).toBeEnabled();
  const savedPlans = await (await page.request.get("/api/v1/plans")).json();
  expect(savedPlans).toHaveLength(2);
  const fullPlan = savedPlans.find((plan: { document: { inventory?: { request?: { metadata?: unknown[] } } } }) => Array.isArray(plan.document.inventory?.request?.metadata) && plan.document.inventory.request.metadata.length > 0)!;
  expect(fullPlan).toBeDefined();
  const requiredBytes = fullPlan.document.required_bytes;
  expect(requiredBytes).toBeGreaterThan(64 * 1024 * 1024);
  await expect(plans.locator(".storage-estimate")).toHaveText(`${requiredBytes.toLocaleString()} bytes`);
  const layout = await page.evaluate(() => ({
    width: document.documentElement.scrollWidth, viewport: window.innerWidth,
    overflow: [...document.querySelectorAll("body *")].map((element) => ({
      tag: element.tagName, id: element.id, class: element.className,
      right: element.getBoundingClientRect().right,
    })).filter((element) => element.right > window.innerWidth).slice(0, 30),
  }));
  expect(layout.width, JSON.stringify(layout)).toBeLessThanOrEqual(layout.viewport);
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  record({ storage_estimate_reviewed: true, preview_ready: true, review_missing_bindings: Boolean(missing && !missing.endsWith("None")),
    blocked_without_bindings: blocked });
});

test("structure phase executes Git-only before identity administration bindings", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 });
  await prepareTargetPlan(page, { structureOnly: true });
  const plans = page.locator(".plans-panel");
  await activate(page, plans.getByRole("button", { name: "Request prerequisite preview" }));
  await expect(plans.locator(".preview-box dd").filter({ hasText: /^passed$/ })).toBeVisible({ timeout: 60_000 });
  await expect(plans.getByRole("button", { name: "Start reviewed plan" })).toBeEnabled();
  await activate(page, plans.getByRole("button", { name: "Start reviewed plan" }));
  await expect(plans.locator(".plan-detail-heading")).toContainText("Confirmed", { timeout: 60_000 });
  record({ structure_only: true, structure_plan_confirmed: true });
});

test("phase5 executes the reviewed real first import", async ({ page }) => {
  await login(page);
  const plans = page.locator(".plans-panel");
  const draft = plans.locator(".plan-row").filter({ has: page.locator('.plan-status[data-status="draft"]') });
  await expect(draft).toHaveCount(1);
  await activate(page, draft);
  await expect(plans.locator(".preview-box dd").filter({ hasText: /^passed$/ })).toBeVisible();
  await expect(plans.getByRole("button", { name: "Start reviewed plan" })).toBeEnabled();
  await activate(page, plans.getByRole("button", { name: "Start reviewed plan" }));
  await expect(plans.locator(".plan-detail-heading")).toContainText("Confirmed", { timeout: 60_000 });
  await page.screenshot({ path: test.info().outputPath("real-first-import-confirmed.png"), fullPage: true });
  record({ confirmed: true });
});

test("phase3 observes the confirmed plan after an application process restart", async ({ page }) => {
  const mutations: string[] = [];
  page.on("request", (request) => {
    if (request.method() !== "GET" && /\/api\/v1\/(packages|package-uploads|plans)(\/|$)/.test(new URL(request.url()).pathname)) mutations.push(request.url());
  });
  await login(page);
  await expect(page.locator('.plan-row .plan-status[data-status="confirmed"]')).toHaveCount(2);
  await activate(page, page.locator(".plan-row").last());
  await expect(page.locator(".plan-detail-heading")).toContainText("Confirmed");
  await expect(page.locator(".operation-list")).toContainText("create comment");
  await expect(page.locator(".package-row")).toHaveCount(1);
  await page.reload();
  await expect(page.locator('.plan-row .plan-status[data-status="confirmed"]')).toHaveCount(2);
  await activate(page, page.locator(".plan-row").last());
  await expect(page.locator(".plan-detail-heading")).toContainText("Confirmed");
  expect(mutations).toEqual([]);
  record({ read_only: true });
});


test("phase4 rejects an occupied target before execution", async ({ page }) => {
  await prepareTargetPlan(page);
  const plans = page.locator(".plans-panel");
  await expect(plans.getByRole("button", { name: "Start reviewed plan" })).toBeDisabled();
  await activate(page, plans.getByRole("button", { name: "Request prerequisite preview" }));
  await expect(plans.locator(".preview-box dd").filter({ hasText: /^blocked$/ })).toBeVisible({ timeout: 60_000 });
  await expect(plans.locator(".preview-box")).toContainText("structure:");
  await expect(plans.getByRole("button", { name: "Start reviewed plan" })).toBeDisabled();
  const conflict = plans.locator(".operation-list li").filter({ hasText: "Conflict — review required" });
  await expect(conflict).toHaveCount(1);
  await activate(page, conflict.getByText("Operation details", { exact: true }));
  await expect(conflict).toContainText("already exists but is not bound to this origin");
  await page.setViewportSize({ width: 1440, height: 900 });
  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  record({ collision_blocked: true });
});

test("phase6 reopens and approves restored directory conflicts", async ({ page }) => {
  await page.setViewportSize({ width: 1024, height: 768 });
  await login(page);
  const identity = page.locator(".identity-panel");
  await activate(page, identity.getByRole("button", { name: "Manage identities" }));
  await expect(identity.getByRole("heading", { name: "Identity administration" })).toBeVisible();

  const bindings = [
    ["issue-author", "ldap-reader"],
    ["comment-author", "ldap-writer"],
  ] as const;
  for (const [sourceLogin, targetLogin] of bindings) {
    const card = identity.locator(".identity-card", { hasText: `${sourceLogin} → ${targetLogin}` });
    await expect(card).toHaveCount(1);
    await expect(card.getByText("conflict", { exact: true })).toBeVisible();
    await expect(card).toContainText("Target directory evidence");
    await expect(card).toContainText("native source");
    await enter(page, card.getByLabel(`Credential reference for ${sourceLogin}`), targetLogin);
    await activate(page, card.getByRole("button", { name: "Reopen" }));
    await expect(card.getByText("pending", { exact: true })).toBeVisible();
    await expect(card.getByRole("button", { name: "Approve" })).toBeEnabled();
    await activate(page, card.getByRole("button", { name: "Approve" }));
    await expect(card.getByText("approved", { exact: true })).toBeVisible();
    await activate(page, card.getByRole("button", { name: "View events" }));
    await expect(card.getByLabel("Candidate events")).toContainText("approved");
  }

  expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
  await page.reload();
  await activate(page, page.locator(".identity-panel").getByRole("button", { name: "Manage identities" }));
  const persisted = page.locator(".identity-panel");
  for (const [sourceLogin, targetLogin] of bindings) {
    const card = persisted.locator(".identity-card", { hasText: `${sourceLogin} → ${targetLogin}` });
    await expect(card.getByText("approved", { exact: true })).toBeVisible();
    await expect(card).toContainText("Target directory evidence");
  }
  expect(keyboardInteractions).toBeGreaterThan(0);
  record({ explicit_review: bindings.length, persisted_approved: bindings.length });
});

test("return-export downloads the joint archive from the isolated B browser", async ({ page }) => {
  if (!sourceDownload) throw new Error("return download path is required");
  await login(page);
  await choose(page, page.getByLabel("Source connection"), "target");
  await choose(page, page.getByLabel("Organization", { exact: true }), "source-export-lab");
  const repository = page.locator(".browse-grid label").filter({
    has: page.getByText("source-export-lab/selected", { exact: true }),
  });
  await check(page, repository.getByRole("checkbox"));
  await tabTo(page, page.getByRole("radio", { name: "Create a first-import package" }));
  await page.keyboard.press("ArrowRight");
  await expect(page.getByRole("radio", { name: /Return selected Git changes/ })).toBeChecked();
  const receipts = page.getByLabel("Admitted forward package");
  const receipt = receipts.locator('option:not([value=""])');
  await expect(receipt).toHaveCount(1);
  await choose(page, receipts, (await receipt.getAttribute("value"))!);
  await choose(page, page.getByLabel("Recipient registration"), "source");
  await check(page, page.getByLabel("Include supported metadata changes"));
  const submitted = page.waitForResponse((response) =>
    response.request().method() === "POST" && new URL(response.url()).pathname === "/api/v1/exports",
  );
  await activate(page, page.getByRole("button", { name: "Create and queue export" }));
  const response = await submitted;
  expect(response.ok(), await response.text()).toBeTruthy();
  const queued = await response.json();
  expect(queued.request).toMatchObject({
    mode: "return", version: 6, source_instance_key: "target", recipient_instance_key: "source",
  });
  const row = page.locator(".export-list li").filter({ hasText: queued.export_id });
  await expect(row.locator(".export-status")).toHaveText("ready", { timeout: 60_000 });
  const download = page.waitForEvent("download");
  await activate(page, row.getByRole("link", { name: "Download archive" }));
  await (await download).saveAs(sourceDownload);
  const completed = await (await page.request.get(`/api/v1/exports/${queued.export_id}`)).json();
  record({
    downloaded: true, export_id: queued.export_id, request_version: queued.request.version,
    archive_sha256: completed.archive_sha256, package_digest: completed.package_digest,
  });
});

for (const scenario of [
  { name: "corrupt", step: "upload", status: 422, message: "not a supported, intact GitFerry package" },
  { name: "stale", step: "review", status: 409, message: "baseline differs from the original local export" },
  { name: "wrong-recipient", step: "prerequisites", status: 409, message: "addressed to a different Gitea installation" },
  { name: "wrong-installation", step: "prerequisites", status: 409, message: "addressed to a different Gitea installation" },
] as const) {
  test(`return-reject-${scenario.name} reports the failure and offers no executable plan`, async ({ page }) => {
    if (!archive) throw new Error("return archive fixture is required");
    await login(page);
    const uploads = page.locator(".package-uploads-panel");
    const panel = page.locator(".package-admission-panel");
    await uploads.getByLabel("Package archive (.zip)").setInputFiles(archive);
    const uploaded = page.waitForResponse((response) =>
      response.request().method() === "PUT" &&
      new URL(response.url()).pathname.startsWith("/api/v1/package-uploads/"),
    );
    await activate(page, uploads.getByRole("button", { name: "Send package" }));
    const upload = await uploaded;
    const uploadId = new URL(upload.url()).pathname.split("/").pop()!;
    const row = uploads.getByRole("button", { name: new RegExp(uploadId) });
    const receiptResponse = await page.request.get(`/api/v1/package-uploads/${uploadId}`);
    expect(receiptResponse.ok()).toBe(true);
    const receipt = await receiptResponse.json();
    expect(receipt).toMatchObject({
      upload_id: uploadId, status: scenario.step === "upload" ? "failed" : "ready",
    });
    expect(receipt.archive_sha256).toMatch(/^[a-f0-9]{64}$/);
    let rejected = upload;
    let message: string;
    if (scenario.step === "upload") {
      const alert = uploads.getByRole("alert");
      await expect(alert).toContainText(scenario.message);
      message = await alert.innerText();
      await activate(page, uploads.getByRole("button", { name: "Refresh uploads" }));
      await expect(row.locator(".package-status")).toHaveText("Failed");
      await activate(page, row);
      await expect(uploads.getByRole("alert")).toContainText("Validation failed");
      await expect(panel).toHaveCount(0);
    } else {
      expect(upload.ok()).toBe(true);
      const { package_ref: packageRef } = receipt;
      expect(packageRef).toBe(uploadId);
      await expect(row.locator(".package-status")).toHaveText("Ready for review");
      await activate(page, row);
      if (scenario.step === "prerequisites") {
        await expect(uploads.locator(".package-summary")).toContainText("Recipient: source");
      }
      await choose(page, panel.getByLabel("Locally approved target"), scenario.name === "wrong-recipient" ? "target" : "source");
      const rejection = page.waitForResponse((response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname === `/api/v1/packages/${packageRef}/${scenario.step}`,
      );
      await activate(page, panel.getByRole("button", { name: "Load prerequisites" }));
      if (scenario.step === "review") {
        await expect(panel.getByRole("heading", { name: "Sender proposal" })).toBeVisible();
        await activate(page, panel.getByRole("button", { name: "Admit package locally" }));
      }
      rejected = await rejection;
      const alert = panel.getByRole("alert");
      await expect(alert).toContainText(scenario.message);
      message = await alert.innerText();
      if (scenario.step === "review") {
        await expect(panel.getByRole("button", { name: "Review plan selection" })).toBeDisabled();
      } else {
        await expect(panel.getByRole("button", { name: "Admit package locally" })).toHaveCount(0);
      }
      await expect(panel.getByRole("button", { name: "Prepare draft for Transfer plans" })).toHaveCount(0);
    }
    expect(rejected.status()).toBe(scenario.status);
    expect((await new AxeBuilder({ page }).analyze()).violations).toEqual([]);
    record({ http_status: rejected.status(), visible_error: message, stage: scenario.step, no_draft_action: true, received_sha256: receipt.archive_sha256 });
  });
}

test("return-drift displays baseline, desired ref and saved live target conflict", async ({ page }) => {
  const localEvidence = process.env.GITFERRY_INTEGRATION_OPERATOR_EVIDENCE;
  if (!localEvidence) throw new Error("local A drift evidence is required");
  const observed = JSON.parse(readFileSync(localEvidence, "utf8")) as {
    plan_id: string; operation_id: string; ref: string; original_oid: string | null;
    desired_oid: string; observed_oid: string;
  };
  await login(page);
  const localPlan = await (await page.request.get(`/api/v1/plans/${observed.plan_id}`)).json();
  expect(localPlan.status).toBe("blocked");
  const plans = page.locator(".plans-panel");
  await activate(page, plans.locator(".plan-row").filter({ hasText: localPlan.round_key }));
  const step = localPlan.operations.find((item: { operation_id: string }) =>
    item.operation_id === observed.operation_id,
  );
  expect(step.status).toBe("conflict");
  const conflict = plans.locator(".operation-list > li").filter({
    has: page.getByText("Conflict — review required", { exact: true }),
  });
  await expect(conflict).toHaveCount(1);
  await activate(page, conflict.getByText("Origin and comparison", { exact: true }));
  for (const [label, object_id] of [
    ["Original baseline", observed.original_oid],
    ["Desired values", observed.desired_oid],
    ["Last recorded target observation", observed.observed_oid],
  ] as const) {
    const facts = conflict.getByText(label, { exact: true }).locator("xpath=following-sibling::dd[1]/pre");
    await expect(facts).toBeVisible();
    expect(JSON.parse(await facts.innerText())).toEqual({ ref: observed.ref, object_id });
  }
  await expect(plans.getByRole("button", { name: "Start reviewed plan" })).toBeDisabled();
  await checkReturnDesktop(page);
  record({ comparison_verified: true, conflict_blocks_start: true });
});

test("return-import keeps an ambiguous issue write and its dependent comment halted", async ({ page }) => {
  if (!archive) throw new Error("the B browser download is required");
  await login(page);
  await page.getByLabel("Package archive (.zip)").setInputFiles(archive);
  await activate(page, page.getByRole("button", { name: "Send package" }));
  const uploaded = page.locator(".package-row").first();
  await expect(uploaded.locator(".package-status")).toHaveText("Ready for review", { timeout: 30_000 });
  await activate(page, uploaded);
  const panel = page.locator(".package-admission-panel");
  await choose(page, panel.getByLabel("Locally approved target"), "source");
  const prerequisitesResponse = page.waitForResponse((response) =>
    response.request().method() === "POST" && response.url().endsWith("/prerequisites"),
  );
  await activate(page, panel.getByRole("button", { name: "Load prerequisites" }));
  const provenance = await (await prerequisitesResponse).json();
  expect(provenance.recipient.instance_key).toBe("source");
  expect(provenance.forward_reference.digest_sha256).toMatch(/^[a-f0-9]{64}$/);
  await expect(panel.getByText(provenance.forward_reference.package_id, { exact: true })).toBeVisible();
  await expect(panel.getByText(provenance.forward_reference.digest_sha256, { exact: true })).toBeVisible();
  await expect(panel.getByText(
    `${provenance.recipient.instance_key} · ${provenance.recipient.installation_marker}`, { exact: true },
  )).toBeVisible();
  await expect(panel.getByRole("heading", { name: "Sender proposal" })).toBeVisible();

  const confirmSender = panel.getByRole("button", { name: "Confirm sender locally" });
  if (await confirmSender.isVisible()) {
    await enter(page, panel.getByLabel("Local sender display name"), "Offline B installation");
    await enter(page, panel.getByLabel("Local sender base URL"), "https://target.invalid");
    await activate(page, confirmSender);
    await expect(confirmSender).toHaveCount(0);
  }
  const pendingRealm = panel.locator(".mapping-row").filter({
    has: page.getByRole("button", { name: "Confirm realm locally" }),
  });
  while (await pendingRealm.count()) {
    const count = await pendingRealm.count();
    const realm = pendingRealm.first();
    await enter(page, realm.getByLabel("Display name", { exact: true }), "Reviewed native B accounts");
    await enter(page, realm.getByLabel("External marker"), "synthetic-b");
    await activate(page, realm.getByRole("button", { name: "Confirm realm locally" }));
    await expect(pendingRealm).toHaveCount(count - 1);
  }

  const admit = panel.getByRole("button", { name: "Admit package locally" });
  const review = panel.getByRole("button", { name: "Review plan selection" });
  const prepare = panel.getByRole("button", { name: "Prepare draft for Transfer plans" });
  await activate(page, admit);
  await activate(page, review);
  await expect(panel.getByRole("heading", { name: "Plan review", exact: true })).toBeVisible();
  await expect(prepare).toBeDisabled();
  await expect(panel.getByText("Missing bindings", { exact: true }).locator("..")).not.toHaveText("Missing bindingsNone");

  for (const [login, actor] of [["ldap-reader", "issue-author"], ["ldap-writer", "comment-author"]]) {
    const identity = panel.locator(".identity-row").filter({ has: page.getByText(login, { exact: true }) });
    await expect(identity).toHaveCount(1);
    await enter(page, identity.getByLabel("Target login", { exact: true }), actor);
    await enter(page, identity.getByLabel(/Author credential reference/), `joint-return-${actor}`);
    await activate(page, identity.getByRole("button", { name: "Check target account" }));
    const bind = identity.getByRole("button", { name: "Confirm binding", exact: true });
    await activate(page, bind);
    await expect(identity).toContainText(`Already bound to ${actor}`);
  }
  await activate(page, admit);
  await activate(page, review);
  await expect(prepare).toBeEnabled();
  const submitted = page.waitForResponse((response) => response.url().endsWith("/prepare-plan"));
  await activate(page, prepare);
  const response = await submitted;
  expect(response.ok(), await response.text()).toBeTruthy();
  const prepared = await response.json();
  const plans = page.locator(".plans-panel");
  const selectedRef = "refs/heads/joint-metadata-return";
  const gitChange = plans.locator(".operation-list > li").filter({ hasText: "push git ref" })
    .filter({ has: page.getByText(selectedRef, { exact: true }) });
  const comparison = gitChange.getByText("Origin and comparison", { exact: true });
  await activate(page, comparison);
  await expect(gitChange.getByText("No target values have been recorded for this operation.")).toBeVisible();
  await activate(page, plans.getByRole("button", { name: "Request prerequisite preview" }));
  await expect(plans.locator(".preview-box dd").filter({ hasText: /^passed$/ })).toBeVisible({ timeout: 60_000 });
  const observed = gitChange.locator('dt:has-text("Last recorded target observation") + dd pre');
  await expect(observed).toContainText(selectedRef);
  await expect(observed).toContainText('"object_id": null');
  await activate(page, plans.getByRole("button", { name: "Start reviewed plan" }));
  await expect(plans.locator(".plan-detail-heading").getByRole("status"))
    .toContainText("Blocked", { timeout: 60_000 });
  const uncertain = plans.locator(".operation-list > li").filter({ hasText: "create issue" });
  await expect(uncertain.getByText("Reconciliation required — may already be written")).toBeVisible();
  await expect(plans.getByText("Waiting for parent — not sent").first()).toBeVisible();
  await expect(plans.getByRole("button", { name: "Start reviewed plan" })).toBeDisabled();
  await checkReturnDesktop(page);
  record({
    blocked_without_bindings: true, outcome_unknown: true, blocked_parent: true, plan_id: prepared.plan_id,
    forward_reference_reviewed: true, git_observation_reviewed_before_start: true,
  });
});

test("return-recover verifies a native candidate after restart and confirms locally", async ({ page }) => {
  const localEvidence = process.env.GITFERRY_INTEGRATION_OPERATOR_EVIDENCE;
  if (!localEvidence) throw new Error("local A operator inspection is required");
  const candidate = JSON.parse(readFileSync(localEvidence, "utf8")) as {
    plan_id: string; operation_id: string; native_id: string; issue_index: number;
    native_author: string; native_title: string; native_body: string; decoy_id: string; decoy_index: number;
  };
  await login(page);
  const localPlan = await (await page.request.get(`/api/v1/plans/${candidate.plan_id}`)).json();
  expect(localPlan.status).toBe("blocked");
  const uncertain = localPlan.operations.find((item: { operation_id: string }) =>
    item.operation_id === candidate.operation_id,
  );
  expect(uncertain).toMatchObject({ status: "outcome_unknown", target_global_id: null });
  const plans = page.locator(".plans-panel");
  await activate(page, plans.locator(".plan-row").filter({ hasText: localPlan.round_key }));
  const operation = plans.locator(".operation-list > li").filter({ hasText: "create issue" });
  await expect(operation.getByText("Reconciliation required — may already be written")).toBeVisible();
  await activate(page, operation.getByText("Verify an existing target", { exact: true }));
  const id = operation.getByLabel("Target global ID", { exact: true });
  const issueIndex = operation.getByLabel("Repository issue number", { exact: true });
  const checkTarget = operation.getByRole("button", { name: "Check target", exact: true });
  const confirm = operation.getByRole("button", { name: "Confirm verified outcome", exact: true });

  await enter(page, id, candidate.decoy_id);
  await enter(page, issueIndex, String(candidate.decoy_index));
  const rejected = page.waitForResponse((response) =>
    response.request().method() === "POST" && response.url().endsWith(`/${candidate.operation_id}/reconciliation/preview`),
  );
  await activate(page, checkTarget);
  const decoyResponse = await rejected;
  expect(decoyResponse.status()).toBe(409);
  expect(await decoyResponse.json()).toMatchObject({ error: { code: "reconciliation_unverified" } });
  await expect(operation.getByRole("alert")).toBeVisible();
  const afterDecoy = await (await page.request.get(`/api/v1/plans/${candidate.plan_id}`)).json();
  expect(afterDecoy.operations.find((item: { operation_id: string }) =>
    item.operation_id === candidate.operation_id,
  )).toMatchObject({ status: "outcome_unknown", target_global_id: null });
  await expect(confirm).toHaveCount(0);
  await expect(operation.getByText("Reconciliation required — may already be written")).toBeVisible();

  await enter(page, id, candidate.native_id);
  await enter(page, issueIndex, String(candidate.issue_index));
  await activate(page, checkTarget);
  await expect(operation.getByRole("heading", { name: "Verified live target" })).toBeFocused();
  await checkReturnDesktop(page);
  await expect(operation.getByRole("heading", { name: "Verified live target" })).toBeFocused();
  const proof = operation.locator(".reconciliation dl");
  await expect(proof.locator('dt:has-text("Instance") + dd')).toHaveText("source");
  await expect(proof.locator('dt:has-text("Repository") + dd')).toHaveText("source-export-lab/selected");
  await expect(proof.locator('dt:has-text("Global ID") + dd')).toHaveText(candidate.native_id);
  await expect(proof.locator('dt:has-text("Issue number") + dd')).toHaveText(String(candidate.issue_index));
  await expect(proof.getByText(candidate.native_author, { exact: true })).toBeVisible();
  await expect(proof.locator("pre")).toContainText(JSON.stringify(candidate.native_body));
  await expect(operation.locator(".reconciliation pre", { hasText: candidate.native_title })).toBeVisible();
  await expect(operation.getByText("Reconciliation required — may already be written")).toBeVisible();
  await activate(page, confirm);
  await expect(operation.getByText("Confirmed", { exact: true })).toBeVisible();

  await expect(plans.getByText("Waiting for parent — not sent").first()).toBeVisible();
  await activate(page, operation.getByText("Origin and comparison", { exact: true }));
  await expect(operation.getByText("Confirmed by explicit reconciliation")).toBeVisible();
  const auditTime = await operation.locator(
    'dt:has-text("Confirmed by explicit reconciliation") + dd time',
  ).getAttribute("datetime");
  expect(auditTime).toMatch(/^\d{4}-\d{2}-\d{2}T/);
  record({
    plan_id: candidate.plan_id, unknown_after_restart: true, wrong_candidate_rejected: true,
    target_verified_before_confirmation: true, issue_confirmed: true, reconciliation_recorded_at: auditTime,
  });
});

test("return-resume executes dependent writes after the parent was confirmed locally", async ({ page }) => {
  const localEvidence = process.env.GITFERRY_INTEGRATION_OPERATOR_EVIDENCE;
  if (!localEvidence) throw new Error("local A operator inspection is required");
  const candidate = JSON.parse(readFileSync(localEvidence, "utf8")) as {
    plan_id: string; operation_id: string;
  };
  await login(page);
  const localPlan = await (await page.request.get(`/api/v1/plans/${candidate.plan_id}`)).json();
  const saved = localPlan.operations.find((item: { operation_id: string }) =>
    item.operation_id === candidate.operation_id,
  );
  expect(saved).toMatchObject({ status: "confirmed" });
  const plans = page.locator(".plans-panel");
  await activate(page, plans.locator(".plan-row").filter({ hasText: localPlan.round_key }));
  await expect(plans.getByText("Waiting for parent — not sent").first()).toBeVisible();
  await activate(page, plans.getByRole("button", { name: "Retry prerequisite preview" }));
  await expect(plans.locator(".preview-box dd").filter({ hasText: /^passed$/ })).toBeVisible({ timeout: 60_000 });
  await activate(page, plans.getByRole("button", { name: "Start reviewed plan" }));
  await expect(plans.locator(".plan-detail-heading").getByRole("status"))
    .toContainText("Confirmed", { timeout: 60_000 });
  await expect(plans.getByText("Waiting for parent — not sent")).toHaveCount(0);
  record({ plan_id: candidate.plan_id, confirmed: true, announced_confirmation: true });
});

test("return-restart reopens durable comparison and results on A without writing", async ({ page }) => {
  const mutations: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (request.method() !== "GET" && /\/api\/v1\/(packages|package-uploads|plans)(\/|$)/.test(path)) {
      mutations.push(path);
    }
  });
  await login(page);
  const saved = await (await page.request.get("/api/v1/plans")).json();
  const candidates = saved.filter((plan: { status: string; document: { inventory: { request: { mode: string; metadata?: unknown[] } } } }) =>
    plan.status === "confirmed" && plan.document.inventory.request.mode === "return" &&
    Boolean(plan.document.inventory.request.metadata?.length),
  );
  expect(candidates).toHaveLength(1);
  const selected = candidates[0];
  const row = page.locator(".plan-row").filter({ hasText: selected.round_key });
  await activate(page, row);
  await expect(page.locator(".plan-detail-heading")).toContainText("Confirmed");
  const reconciledIssue = page.locator(".operation-list > li").filter({ hasText: "create issue" });
  await activate(page, reconciledIssue.getByText("Origin and comparison", { exact: true }));
  await expect(reconciledIssue.getByText("Confirmed by explicit reconciliation")).toBeVisible();
  const auditTime = await reconciledIssue.locator(
    'dt:has-text("Confirmed by explicit reconciliation") + dd time',
  ).getAttribute("datetime");
  expect(auditTime).toMatch(/^\d{4}-\d{2}-\d{2}T/);
  const change = page.locator(".operation-list > li").filter({ hasText: "update issue" });
  await activate(page, change.getByText("Origin and comparison", { exact: true }));
  await expect(change.getByText("Original baseline", { exact: true })).toBeVisible();
  await expect(change.getByText("Target mapping", { exact: true })).toBeVisible();
  await page.reload();
  await activate(page, row);
  await expect(page.locator(".plan-detail-heading")).toContainText("Confirmed");
  expect(mutations).toEqual([]);
  record({ read_only: true, plan_id: selected.plan_id, reconciliation_recorded_at: auditTime });
});

test("return-replay reopens the same confirmed plan through local package review", async ({ page }) => {
  const planMutations: string[] = [];
  page.on("request", (request) => {
    const path = new URL(request.url()).pathname;
    if (request.method() !== "GET" && /\/api\/v1\/plans(\/|$)/.test(path)) {
      planMutations.push(path);
    }
  });
  await login(page);
  const plans = await (await page.request.get("/api/v1/plans")).json();
  const candidates = plans.filter((plan: { status: string; document: { inventory: { request: { mode: string; metadata?: unknown[] } } } }) =>
    plan.status === "confirmed" && plan.document.inventory.request.mode === "return" &&
    Boolean(plan.document.inventory.request.metadata?.length),
  );
  expect(candidates).toHaveLength(1);
  const original = candidates[0];
  const uploaded = page.locator(".package-row").first();
  await expect(uploaded.locator(".package-status")).toHaveText("Ready for review");
  await activate(page, uploaded);
  const panel = page.locator(".package-admission-panel");
  await choose(page, panel.getByLabel("Locally approved target"), "source");
  await activate(page, panel.getByRole("button", { name: "Load prerequisites" }));
  await expect(panel.getByRole("heading", { name: "Sender proposal" })).toBeVisible();
  const admit = panel.getByRole("button", { name: "Admit package locally" });
  await activate(page, admit);
  for (const [login, actor] of [["ldap-reader", "issue-author"], ["ldap-writer", "comment-author"]]) {
    const identity = panel.locator(".identity-row").filter({ has: page.getByText(login, { exact: true }) });
    await enter(page, identity.getByLabel(/Author credential reference/), `joint-return-${actor}`);
  }
  await activate(page, panel.getByRole("button", { name: "Review plan selection" }));
  const prepare = panel.getByRole("button", { name: "Prepare draft for Transfer plans" });
  await expect(prepare).toBeEnabled();
  const response = page.waitForResponse((value) =>
    value.request().method() === "POST" && value.url().endsWith("/prepare-plan"),
  );
  await activate(page, prepare);
  expect(await (await response).json()).toMatchObject({
    plan_id: original.plan_id, digest: original.digest, status: "confirmed",
  });
  const plansPanel = page.locator(".plans-panel");
  await expect(plansPanel.getByText("The confirmed plan was reopened.", { exact: true })).toBeVisible();
  const detail = plansPanel.locator(".plan-detail");
  await expect(detail.locator(".plan-detail-heading").getByRole("status")).toContainText("Confirmed");
  await expect(detail.getByRole("button", { name: "Start reviewed plan" })).toHaveCount(0);
  expect(planMutations).toEqual([]);
  record({ same_confirmed_plan: true, plan_id: original.plan_id });
});
