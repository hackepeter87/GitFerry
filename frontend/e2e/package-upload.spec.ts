import { expect, test } from "@playwright/test";

const ready = {
  upload_id: "upload-01234567-89ab-cdef-0123-456789abcdef", status: "ready", archive_size: 2048, archive_sha256: "a".repeat(64), package_ref: "pkg.synthetic", package_digest: "b".repeat(64), error_code: null,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", summary: { package_id: "pkg.synthetic", sender: { instance_key: "source.synthetic", installation_marker: "install-source" }, recipient: { instance_key: "target.synthetic", installation_marker: "install-target" }, repositories: ["synthetic-org/repo"], metadata_present: true, inventory_complete: false, limitations: ["Files only; identity approval is separate"] },
};

async function open(page: import("@playwright/test").Page, list: unknown[] = []): Promise<void> {
  await page.route("**/api/v1/auth/status", (route) => route.fulfill({ json: { bootstrapRequired: false } }));
  await page.route("**/api/v1/auth/session", (route) => route.fulfill({ json: { authenticated: true, principal: { username: "synthetic.admin", role: "admin" } } }));
  await page.route("**/api/v1/connections", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/plans", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/exports/recipients", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/exports", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/package-uploads", (route) => route.fulfill({ json: list }));
  await page.route("**/api/v1/packages", (route) => route.fulfill({ json: [] }));
  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Upload a migration package" })).toBeVisible();
}

test("submits raw archive with immutable ID and size header", async ({ page }) => {
  let request: import("@playwright/test").Request | undefined;
  await page.route("**/api/v1/package-uploads/upload-*", async (route) => {
    request = route.request(); await route.fulfill({ json: { ...ready, upload_id: new URL(route.request().url()).pathname.split("/").at(-1), status: "validating", summary: null } });
  });
  await open(page);
  await page.getByLabel("Package archive (.zip)").setInputFiles({ name: "package.zip", mimeType: "application/zip", buffer: Buffer.from("synthetic zip") });
  await page.getByRole("button", { name: "Send package" }).focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("status")).toContainText("Package received");
  expect(request?.method()).toBe("PUT");
  expect(await request?.headerValue("content-type")).toBe("application/zip");
  expect(await request?.headerValue("x-gitferry-archive-size")).toBe(String(Buffer.from("synthetic zip").length));
  expect(new URL(request!.url()).pathname).toMatch(/^\/api\/v1\/package-uploads\/upload-[0-9a-f-]{36}$/);
});

test("reloads with GET only and shows ready files-only scope", async ({ page }) => {
  const methods: string[] = [];
  await page.route("**/api/v1/package-uploads", async (route) => { methods.push(route.request().method()); await route.fulfill({ json: [ready] }); });
  await page.route("**/api/v1/package-uploads/upload-01234567-89ab-cdef-0123-456789abcdef", async (route) => { methods.push(route.request().method()); await route.fulfill({ json: ready }); });
  await open(page, [ready]);
  await page.getByRole("button", { name: /upload-01234567-89ab-cdef-0123-456789abcdef/ }).click();
  await expect(page.getByText("The archive files have been validated.")).toBeVisible();
  await expect(page.getByText("synthetic-org/repo", { exact: true })).toBeVisible();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: test.info().outputPath("package-upload-01234567-89ab-cdef-0123-456789abcdef-narrow.png"), fullPage: true });
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  await page.reload();
  expect(methods).not.toContain("PUT"); expect(methods).not.toContain("POST");
});

test("resumes failed validation with the same ID and displays server conflict", async ({ page }) => {
  const failed = { ...ready, upload_id: "upload-failed", status: "failed", summary: null, error_code: "archive-conflict" };
  let resumed = false;
  await page.route("**/api/v1/package-uploads/upload-failed", async (route) => { await route.fulfill({ json: resumed ? { ...ready, upload_id: "upload-failed" } : failed }); });
  await page.route("**/api/v1/package-uploads/upload-failed/resume", async (route) => { resumed = true; await route.fulfill({ status: 409, json: { error: { code: "upload_conflict", message: "archive-conflict" } } }); });
  await open(page, [failed]);
  await page.getByRole("button", { name: /upload-failed/ }).click();
  await expect(page.getByRole("alert").first()).toContainText("archive-conflict");
  await page.getByRole("button", { name: "Restart validation" }).click();
  await expect(page.getByRole("alert").first()).toContainText("archive-conflict");
  expect(resumed).toBe(true);
});

test("shows cancellation and restarts validation from the retained archive", async ({ page }) => {
  const cancelled = { ...ready, upload_id: "upload-cancelled", status: "failed", summary: null, error_code: "upload-cancelled" };
  let resumed = false;
  await page.route("**/api/v1/package-uploads/upload-cancelled", (route) => route.fulfill({ json: resumed ? { ...ready, upload_id: "upload-cancelled" } : cancelled }));
  await page.route("**/api/v1/package-uploads/upload-cancelled/resume", async (route) => {
    expect(route.request().method()).toBe("POST");
    resumed = true;
    await route.fulfill({ json: { ...ready, upload_id: "upload-cancelled" } });
  });
  await open(page, [cancelled]);
  await page.getByRole("button", { name: /upload-cancelled/ }).click();
  await expect(page.getByText("Status:").locator(".." )).toContainText("Cancelled");
  await expect(page.getByRole("alert")).toContainText("confirmed archive are retained");
  await page.getByRole("button", { name: "Restart validation" }).click();
  await expect(page.getByText("Package validation completed.")).toBeVisible();
  expect(resumed).toBe(true);
});

test("enables Stop only after the cancelled upload detail reports validation", async ({ page }) => {
  const cancelled = {
    ...ready,
    upload_id: "upload-cancelled",
    status: "failed",
    summary: null,
    error_code: "upload-cancelled",
    events: [
      { event_id: 1, action: "history_started", from_status: null, to_status: "cancelled", occurred_at: "2026-01-01T00:00:00Z" },
      { event_id: 2, action: "cancel", from_status: "validating", to_status: "cancelled", occurred_at: "2026-01-01T00:01:00Z" },
    ],
  };
  const staleValidating = { ...cancelled, status: "validating", error_code: null };
  const freshValidating = {
    ...staleValidating,
    events: [...cancelled.events, { event_id: 3, action: "resume", from_status: "cancelled", to_status: "validating", occurred_at: "2026-01-01T00:02:00Z" }],
  };
  let releaseResume!: () => void;
  const heldResume = new Promise<void>((resolve) => { releaseResume = resolve; });
  let releaseValidationRead!: () => void;
  const heldValidationRead = new Promise<void>((resolve) => { releaseValidationRead = resolve; });
  let markResumeStarted!: () => void;
  const resumeStarted = new Promise<void>((resolve) => { markResumeStarted = resolve; });
  let markValidationReadStarted!: () => void;
  const validationReadStarted = new Promise<void>((resolve) => { markValidationReadStarted = resolve; });
  let stoppedId = "";
  let detailReads = 0;
  await page.route("**/api/v1/package-uploads/upload-cancelled", async (route) => {
    detailReads++;
    if (detailReads === 1) return route.fulfill({ json: cancelled });
    if (detailReads === 2) {
      markValidationReadStarted();
      await heldValidationRead;
      return route.fulfill({ json: staleValidating });
    }
    await route.fulfill({ json: freshValidating });
  });
  await page.route("**/api/v1/package-uploads/upload-cancelled/resume", async (route) => {
    markResumeStarted();
    await heldResume;
    await route.fulfill({ status: 409, json: { error: { code: "upload_cancelled", message: "Upload cancelled" } } });
  });
  await page.route("**/api/v1/package-uploads/upload-cancelled/cancel", async (route) => {
    stoppedId = new URL(route.request().url()).pathname.split("/").at(-2)!;
    await route.fulfill({ json: cancelled });
  });
  await open(page, [cancelled]);
  await page.getByRole("button", { name: /upload-cancelled/ }).click();
  await page.getByRole("button", { name: "Restart validation" }).click();
  await resumeStarted;
  await validationReadStarted;
  await expect(page.getByText("Validation is starting…", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Stop validation" })).toHaveCount(0);
  releaseValidationRead();
  await expect(page.getByRole("button", { name: "Stop validation" })).toHaveCount(0);
  await expect(page.getByRole("button", { name: "Stop validation" })).toBeVisible();
  await page.getByRole("button", { name: "Stop validation" }).click();
  await expect(page.getByText("Validation cancelled. The confirmed archive is retained; restart validation to continue.", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Stopping…" })).toBeDisabled();
  expect(stoppedId).toBe("upload-cancelled");
  releaseResume();
  await page.waitForResponse((response) => response.url().endsWith("/upload-cancelled/resume"));
  await expect(page.getByRole("button", { name: "Stop validation" })).toHaveCount(0);
  await page.waitForTimeout(600);
  expect(detailReads).toBe(3);
});

test("crash-left validation needs a fresh resume event before Stop", async ({ page }) => {
  const validating = {
    ...ready,
    upload_id: "upload-crash-left",
    status: "validating",
    summary: null,
    error_code: null,
    events: [
      { event_id: 10, action: "history_started", from_status: null, to_status: "validating", occurred_at: "2026-01-01T00:00:00Z" },
      { event_id: 11, action: "resume", from_status: "cancelled", to_status: "validating", occurred_at: "2026-01-01T00:01:00Z" },
    ],
  };
  const freshlyResumed = {
    ...validating,
    events: [...validating.events, { event_id: 12, action: "resume", from_status: "validating", to_status: "validating", occurred_at: "2026-01-01T00:02:00Z" }],
  };
  let releaseResume!: () => void;
  const heldResume = new Promise<void>((resolve) => { releaseResume = resolve; });
  let releaseStaleRead!: () => void;
  const heldStaleRead = new Promise<void>((resolve) => { releaseStaleRead = resolve; });
  let markResumeStarted!: () => void;
  const resumeStarted = new Promise<void>((resolve) => { markResumeStarted = resolve; });
  let markStaleReadStarted!: () => void;
  const staleReadStarted = new Promise<void>((resolve) => { markStaleReadStarted = resolve; });
  let detailReads = 0;
  let stoppedId = "";
  await page.route("**/api/v1/package-uploads/upload-crash-left", async (route) => {
    detailReads++;
    if (detailReads === 1) return route.fulfill({ json: validating });
    if (detailReads === 2) {
      markStaleReadStarted();
      await heldStaleRead;
      return route.fulfill({ json: validating });
    }
    await route.fulfill({ json: freshlyResumed });
  });
  await page.route("**/api/v1/package-uploads/upload-crash-left/resume", async (route) => {
    markResumeStarted();
    await heldResume;
    await route.fulfill({ status: 409, json: { error: { code: "upload_cancelled", message: "Upload cancelled" } } });
  });
  await page.route("**/api/v1/package-uploads/upload-crash-left/cancel", async (route) => {
    stoppedId = new URL(route.request().url()).pathname.split("/").at(-2)!;
    await route.fulfill({ json: { ...validating, status: "failed", error_code: "upload-cancelled" } });
  });
  await open(page, [validating]);
  await page.getByRole("button", { name: /upload-crash-left/ }).click();
  await page.getByRole("button", { name: "Restart validation" }).click();
  await resumeStarted;
  await staleReadStarted;
  await expect(page.getByRole("button", { name: "Stop validation" })).toHaveCount(0);
  releaseStaleRead();
  await expect(page.getByRole("button", { name: "Stop validation" })).toBeVisible();
  await page.getByRole("button", { name: "Stop validation" }).click();
  expect(stoppedId).toBe("upload-crash-left");
  releaseResume();
  await page.waitForResponse((response) => response.url().endsWith("/upload-crash-left/resume"));
  expect(detailReads).toBe(3);
});

test("withholds Stop when resume history cannot be baselined", async ({ page }) => {
  const failed = { ...ready, upload_id: "upload-no-history", status: "failed", summary: null, error_code: "archive-conflict" };
  let releaseResume!: () => void;
  const heldResume = new Promise<void>((resolve) => { releaseResume = resolve; });
  let markResumeStarted!: () => void;
  const resumeStarted = new Promise<void>((resolve) => { markResumeStarted = resolve; });
  const requestOrder: string[] = [];
  let detailReads = 0;
  await page.route("**/api/v1/package-uploads/upload-no-history", async (route) => {
    requestOrder.push("detail");
    detailReads++;
    await route.fulfill({ json: failed });
  });
  await page.route("**/api/v1/package-uploads/upload-no-history/resume", async (route) => {
    requestOrder.push("resume");
    markResumeStarted();
    await heldResume;
    await route.fulfill({ json: { ...ready, upload_id: "upload-no-history" } });
  });
  await open(page, [failed]);
  await page.getByRole("button", { name: /upload-no-history/ }).click();
  await page.getByRole("button", { name: "Restart validation" }).click();
  await resumeStarted;
  expect(requestOrder.slice(-2)).toEqual(["detail", "resume"]);
  await expect(page.getByText("Validation is starting…", { exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Stop validation" })).toHaveCount(0);
  await page.waitForTimeout(600);
  expect(detailReads).toBe(2);
  releaseResume();
  await expect(page.getByText("Package validation completed.")).toBeVisible();
  await expect(page.getByRole("button", { name: "Stop validation" })).toHaveCount(0);
});

test("does not offer Stop while rechecking an already ready upload", async ({ page }) => {
  let releaseResume!: () => void;
  const heldResume = new Promise<void>((resolve) => { releaseResume = resolve; });
  let markResumeStarted!: () => void;
  const resumeStarted = new Promise<void>((resolve) => { markResumeStarted = resolve; });
  let detailReads = 0;
  await page.route("**/api/v1/package-uploads/upload-01234567-89ab-cdef-0123-456789abcdef", (route) => { detailReads++; return route.fulfill({ json: ready }); });
  await page.route("**/api/v1/package-uploads/upload-01234567-89ab-cdef-0123-456789abcdef/resume", async (route) => {
    markResumeStarted();
    await heldResume;
    await route.fulfill({ json: ready });
  });
  await open(page, [ready]);
  await page.getByRole("button", { name: /upload-01234567-89ab-cdef-0123-456789abcdef/ }).click();
  await page.getByRole("button", { name: "Restart validation" }).click();
  await resumeStarted;
  await expect(page.getByRole("button", { name: "Stop validation" })).toHaveCount(0);
  releaseResume();
  await expect(page.getByText("Package validation completed.")).toBeVisible();
  expect(detailReads).toBe(1);
});


test("a second completed file receives a new upload ID", async ({ page }) => {
  const ids: string[] = [];
  await page.route("**/api/v1/package-uploads/upload-*", async (route) => {
    const id = new URL(route.request().url()).pathname.split("/").at(-1)!;
    ids.push(id); await route.fulfill({ json: { ...ready, upload_id: id } });
  });
  await open(page);
  for (const name of ["first.zip", "second.zip"]) {
    await page.getByLabel("Package archive (.zip)").setInputFiles({ name, mimeType: "application/zip", buffer: Buffer.from("synthetic zip") });
    await page.getByRole("button", { name: "Send package" }).click();
    await expect(page.getByRole("status")).toContainText("received and validated");
    await expect(page.getByRole("button", { name: "Send package" })).toBeDisabled();
  }
  expect(ids).toHaveLength(2); expect(ids[0]).not.toBe(ids[1]);
});

test("lost reply preserves ID across reload and retries only on explicit submission", async ({ page }) => {
  const ids: string[] = [];
  await page.route("**/api/v1/package-uploads/upload-*", async (route) => {
    ids.push(new URL(route.request().url()).pathname.split("/").at(-1)!);
    if (ids.length === 1) await route.abort("failed");
    else await route.fulfill({ json: { ...ready, upload_id: ids[0] } });
  });
  await open(page);
  const archive = { name: "retry.zip", mimeType: "application/zip", buffer: Buffer.from("synthetic zip") };
  await page.getByLabel("Package archive (.zip)").setInputFiles(archive);
  await page.getByRole("button", { name: "Send package" }).click();
  await expect(page.getByRole("alert")).toBeVisible();
  await page.reload();
  await expect(page.getByText(/Saved file: retry.zip/)).toBeVisible();
  expect(ids).toHaveLength(1);
  await page.getByLabel("Package archive (.zip)").setInputFiles(archive);
  await page.getByRole("button", { name: "Send package" }).click();
  await expect(page.getByRole("status")).toContainText("received and validated");
  expect(ids).toEqual([ids[0], ids[0]]);
});

test("late details cannot replace the current selection", async ({ page }) => {
  let release!: () => void;
  const delayed = new Promise<void>((resolve) => { release = resolve; });
  await page.route("**/api/v1/package-uploads/upload-old", async (route) => {
    await delayed; await route.fulfill({ json: { ...ready, upload_id: "upload-old" } });
  });
  await page.route("**/api/v1/package-uploads/upload-01234567-89ab-cdef-0123-456789abcdef", (route) => route.fulfill({ json: ready }));
  await open(page, [{ ...ready, upload_id: "upload-old" }, ready]);
  await page.getByRole("button", { name: /upload-old/ }).click();
  await page.getByRole("button", { name: /upload-01234567-89ab-cdef-0123-456789abcdef/ }).click();
  await expect(page.getByRole("heading", { name: "upload-01234567-89ab-cdef-0123-456789abcdef", exact: true })).toBeVisible();
  const oldReply = page.waitForResponse("**/api/v1/package-uploads/upload-old");
  release(); await oldReply;
  await expect(page.getByRole("heading", { name: "upload-01234567-89ab-cdef-0123-456789abcdef", exact: true })).toBeVisible();
});

test("confirms retention cleanup by keyboard and reports protected uploads", async ({ page }) => {
  let posts = 0;
  await page.context().addCookies([{
    name: "gitferry_csrf",
    value: "synthetic-csrf",
    url: "http://127.0.0.1:4173",
  }]);
  await page.route("**/api/v1/storage/retention/status", (route) => route.fulfill({ json: {
    filesystems: [{
      roles: ["packages", "state", "work"],
      capacity_bytes: 10 * 1024 ** 3,
      occupied_bytes: 2 * 1024 ** 3,
      available_bytes: 8 * 1024 ** 3,
    }],
    isolated_data_mount: false,
    maximum_upload_bytes: 64 * 1024 ** 3,
    minimum_reserve_bytes: 256 * 1024 ** 2,
    reserve_percent: 10,
    archive_evidence_records: 4,
    transfer_storage_limit_bytes: 5 * 1024 ** 3,
  } }));
  await page.route("**/api/v1/storage/retention/release/ready-existing", async (route) => {
    expect(route.request().method()).toBe("POST");
    expect(await route.request().headerValue("x-gitferry-csrf")).toBe("synthetic-csrf");
    await route.fulfill({ json: {
      status: "released", upload_id: "ready-existing", removed_archive_bytes: 1024 ** 3,
    } });
  });
  await page.route("**/api/v1/storage/retention/cleanup", async (route) => {
    expect(route.request().method()).toBe("POST");
    expect(await route.request().headerValue("x-gitferry-csrf")).toBe("synthetic-csrf");
    posts++;
    await route.fulfill({ json: {
      expired_candidates: 3,
      removed: ["expired"],
      protected: 1,
      failures: [{ upload_id: "unproven", reason: "ownership-unproven" }],
    } });
  });
  await open(page);
  await page.getByRole("button", { name: "Manage expired upload cleanup" }).press("Enter");
  await expect(page.getByRole("list", { name: "Filesystem capacity" })).toContainText("8 GiB available");
  await expect(page.getByText("Transfer filesystem occupancy limit 5 GiB.")).toBeVisible();
  const cleanup = page.getByRole("button", { name: "Clean up expired uploads" });
  page.once("dialog", async (dialog) => { await dialog.dismiss(); });
  await cleanup.press("Enter");
  expect(posts).toBe(0);
  page.once("dialog", async (dialog) => { await dialog.accept(); });
  await cleanup.press("Enter");
  await expect(page.getByRole("status").filter({ hasText: "1 removed" })).toContainText(
    "1 removed, 1 protected, 1 kept after safety checks.",
  );
  await expect(page.getByText("unproven — Ownership could not be verified")).toBeVisible();
  expect(posts).toBe(1);
  await page.getByLabel("Ready upload ID").fill("ready-existing");
  page.once("dialog", async (dialog) => { await dialog.accept(); });
  await page.getByRole("button", { name: "Release redundant ZIP" }).press("Enter");
  await expect(page.getByText("Archive release confirmed. 1 GiB of ZIP data removed by this action.")).toBeVisible();
});
