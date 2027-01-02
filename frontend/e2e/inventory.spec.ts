import { expect, test, type Page } from "@playwright/test";

const source = { instance_key: "source-a", display_name: "Synthetic source A", revision: 7, enabled: true, locally_approved: true };
const classes = ["git_refs", "lfs", "wiki", "organizations", "teams", "permissions", "identities", "issues", "labels", "comments", "attachments", "releases", "release_assets", "pull_requests", "pull_comments", "reviews", "review_comments", "timelines", "reactions", "milestones", "other_content"];
const supported = ["git_refs", "organizations", "teams", "permissions", "identities", "issues", "labels", "comments", "attachments", "releases", "release_assets"];

function documentFor(id: string, requested: string[], blocked: boolean) {
  return { format: "gitferry.content-inventory", schema_version: 1, comparison_version: 1, snapshot_id: id, created_at: "2026-01-01T00:00:00Z", source_instance_key: source.instance_key, source_installation_marker: "install-source-a", gitea_version: "28.4.0", deletion_semantics: "absence-does-not-delete", repositories: [{ repository: "synthetic-org/first", native_id: "101", requested_classes: requested, git_size_estimate_bytes: 2048, size_assumptions: [], classes: classes.map((content_class) => ({ content_class, status: requested.includes(content_class) ? blocked && content_class === "lfs" ? "not-supported" : "observed" : "excluded", count: requested.includes(content_class) && !(blocked && content_class === "lfs") ? 0 : null, objects: [], reason: requested.includes(content_class) ? blocked && content_class === "lfs" ? "Transfer for this class is not implemented" : "" : "Not requested", limitations: [] })) }] };
}

async function open(page: Page, nativeReady = false): Promise<{
  inventoryRequest: () => { requested_classes: string[] } | undefined;
  exportRequest: () => Record<string, unknown> | undefined;
}> {
  let lastRequest: { requested_classes: string[] } | undefined;
  let lastExportRequest: Record<string, unknown> | undefined;
  const jobs = new Map<string, ReturnType<typeof makeJob>>();
  await page.route("**/api/v1/auth/status", (route) => route.fulfill({ json: { bootstrapRequired: false } }));
  await page.route("**/api/v1/auth/session", (route) => route.fulfill({ json: { authenticated: true, principal: { username: "synthetic.admin", role: "admin" } } }));
  await page.route("**/api/v1/connections", (route) => route.fulfill({ json: [source] }));
  await page.route("**/api/v1/plans", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/package-uploads**", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/packages", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/connections/source-a/browse", async (route) => {
    const body = route.request().postDataJSON() as { kind: string };
    await route.fulfill({ json: { instance_key: source.instance_key, profile_revision: source.revision, evidence_digest: "synthetic-evidence", kind: body.kind, organization: body.kind === "repositories" ? "synthetic-org" : null, page: 1, entries: body.kind === "organizations" ? [{ id: "42", name: "synthetic-org" }] : [{ id: "101", repository: "synthetic-org/first", private: false }], next_page: null, inventory_complete: false } });
  });
  await page.route("**/api/v1/inventories/capabilities", (route) => route.fulfill({ json: { classes, supported, schema_version: 1 } }));
  await page.route("**/api/v1/inventories", async (route) => {
    if (route.request().method() === "GET") return route.fulfill({ json: [] });
    const body = route.request().postDataJSON() as { inventory_id: string; request: { requested_classes: string[] } };
    lastRequest = body.request;
    const blocked = !nativeReady && body.request.requested_classes.includes("lfs");
    const value = makeJob(body.inventory_id, blocked ? "blocked" : "queued", body.request.requested_classes);
    jobs.set(body.inventory_id, value);
    return route.fulfill({ status: 202, json: value });
  });
  await page.route(/\/api\/v1\/inventories\/inventory-[^/]+(?:\/(?:cancel|resume))?$/, (route) => {
    const parts = route.request().url().split("/");
    const action = parts.at(-1);
    const id = action === "cancel" || action === "resume" ? parts.at(-2) ?? "inventory-test" : action ?? "inventory-test";
    const saved = jobs.get(id);
    if (route.request().method() === "POST" && (action === "cancel" || action === "resume")) {
      const current = saved ?? makeJob(id, "queued", lastRequest?.requested_classes ?? supported);
      const from = current.status;
      const to = action === "cancel" ? "cancelled" : "queued";
      const value = { ...current, status: to, cancel_requested: action === "cancel", events: [...current.events, { event_id: current.events.length + 1, action: action === "cancel" ? "cancelled" : "resumed", from_status: from, to_status: to, occurred_at: "2026-01-01T00:01:00Z" }] };
      jobs.set(id, value as ReturnType<typeof makeJob>);
      return route.fulfill({ status: 202, json: value });
    }
    const value = saved?.status === "blocked" || saved?.status === "cancelled" ? saved : makeJob(id, "ready", saved?.request.requested_classes ?? lastRequest?.requested_classes ?? supported);
    jobs.set(id, value);
    return route.fulfill({ json: value });
  });
  await page.route("**/api/v1/exports/recipients", (route) => route.fulfill({ json: [{ instance_key: "recipient-b", display_name: "Synthetic recipient B", installation_marker: "install-recipient-b" }] }));
  await page.route("**/api/v1/exports", async (route) => {
    if (route.request().method() === "POST") {
      const body = route.request().postDataJSON() as { export_id: string; request: Record<string, unknown> };
      lastExportRequest = body.request;
      return route.fulfill({ status: 202, json: { ...makeExport(body.export_id, body.request), status: "queued" } });
    }
    return route.fulfill({ json: [] });
  });
  await page.goto("/");
  await page.getByLabel("Source connection").selectOption(source.instance_key);
  await page.getByLabel("Organization", { exact: true }).selectOption("synthetic-org");
  await page.getByRole("checkbox", { name: "synthetic-org/first" }).check();
  await expect(page.getByRole("heading", { name: "Content inventory" })).toBeVisible();
  return { inventoryRequest: () => lastRequest, exportRequest: () => lastExportRequest };
}

function makeExport(exportId: string, request: Record<string, unknown>) {
  return { export_id: exportId, request, capture_status: "prepared", status: "prepared", archive_sha256: null, archive_size: null, error_code: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z" };
}

function makeJob(id: string, status: "queued" | "ready" | "blocked" | "cancelled", requested: string[]) {
  const blocked = status === "blocked";
  const document = documentFor(id, requested, blocked);
  return { inventory_id: id, request: { source_instance_key: source.instance_key, source_profile_revision: source.revision, repositories: [{ repository: "synthetic-org/first", global_id: "101" }], requested_classes: requested }, status, cancel_requested: false, document: status === "queued" || status === "cancelled" ? null : document, document_digest: status === "queued" || status === "cancelled" ? null : "d".repeat(64), summary: status === "queued" || status === "cancelled" ? null : { inventory_complete: !blocked, transfer_ready: !blocked, full_transfer: false, blockers: blocked ? [{ repository: "synthetic-org/first", content_class: "lfs", reason: "Transfer for this class is not implemented" }] : [], excluded_classes: [], known_payload_bytes: 0, objects_without_size: 0, temporary_space_assumption: "Synthetic estimate" }, error_code: null, created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z", events: [{ event_id: 1, action: "created", from_status: null, to_status: "queued", occurred_at: "2026-01-01T00:00:00Z" }] };
}

test("cancels a queued inventory and resumes the same saved selection", async ({ page }) => {
  await open(page);
  await page.getByRole("button", { name: "Inspect selected content" }).click();
  await expect(page.getByRole("heading", { name: "History" })).toBeVisible();
  await expect(page.getByText("created (Queued)")).toBeVisible();
  const row = page.locator(".inventory-row");
  const id = await row.locator("strong").innerText();
  await page.getByRole("button", { name: "Cancel inventory" }).click();
  await expect(row.locator(".inventory-status")).toHaveText("Cancelled");
  await expect(page.getByRole("button", { name: "Resume inventory" })).toBeVisible();
  await page.getByRole("button", { name: "Resume inventory" }).click();
  await expect(page.getByText("Inventory resumed with the same saved selection.")).toBeVisible();
  await expect(page.getByText("Status: Queued")).toBeVisible();
  await expect(row.locator("strong")).toHaveText(id);
});

test("invalidates approval when the selected classes or options change", async ({ page }) => {
  await open(page);
  await page.getByRole("button", { name: "Inspect selected content" }).click();
  await expect(page.getByRole("button", { name: "Use this inventory" })).toBeEnabled();
  await page.getByRole("button", { name: "Use this inventory" }).click();
  await page.locator('input[type="checkbox"][value="lfs"]').check();
  await expect(page.getByRole("button", { name: "Use this inventory" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Create and queue export" })).toBeDisabled();
  await page.getByLabel("Include issues and normal comments").uncheck();
  await expect(page.getByRole("button", { name: "Use this inventory" })).toBeDisabled();
});

test("inspects unsupported content but does not allow exporting a blocked inventory", async ({ page }) => {
  await open(page);
  await page.locator('input[type="checkbox"][value="lfs"]').check();
  await page.getByRole("button", { name: "Inspect selected content" }).click();
  await expect(page.getByRole("status").filter({ hasText: "This inventory is blocked" })).toBeVisible();
  await expect(page.getByRole("status").filter({ hasText: "not transfer-ready" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Use this inventory" })).toBeDisabled();
  await expect(page.getByRole("button", { name: "Create and queue export" })).toBeDisabled();
});

test("native options request v3 with exact selected classes", async ({ page }) => {
  const requests = await open(page, true);
  await page.getByLabel("Include Git LFS objects").check();
  await page.getByLabel("Include native wiki history").check();
  await page.getByRole("button", { name: "Inspect selected content" }).click();
  await expect(page.getByRole("button", { name: "Use this inventory" })).toBeEnabled();
  await expect.poll(() => requests.inventoryRequest()?.requested_classes).toEqual([
    "comments", "git_refs", "identities", "issues", "lfs", "organizations",
    "permissions", "teams", "wiki",
  ]);
  await page.getByRole("button", { name: "Use this inventory" }).click();
  await page.getByLabel("Recipient registration").selectOption("recipient-b");
  await page.getByRole("button", { name: "Create and queue export" }).click();
  await expect.poll(() => requests.exportRequest()).toMatchObject({
    version: 3,
    include_lfs: true,
    include_wiki: true,
  });
});

test("portable metadata options request v4 with exact selected classes", async ({ page }) => {
  const requests = await open(page, true);
  await page.getByLabel("Include labels and issue label assignments").check();
  await page.getByLabel("Include issue and comment attachments").check();
  await page.getByLabel("Include releases and release assets").check();
  await page.getByRole("button", { name: "Inspect selected content" }).click();
  await expect(page.getByRole("button", { name: "Use this inventory" })).toBeEnabled();
  await expect.poll(() => requests.inventoryRequest()?.requested_classes).toEqual([
    "attachments", "comments", "git_refs", "identities", "issues", "labels",
    "organizations", "permissions", "release_assets", "releases", "teams",
  ]);
  await page.getByRole("button", { name: "Use this inventory" }).click();
  await page.getByLabel("Recipient registration").selectOption("recipient-b");
  await page.getByRole("button", { name: "Create and queue export" }).click();
  await expect.poll(() => requests.exportRequest()).toMatchObject({
    version: 4,
    include_labels: true,
    include_attachments: true,
    include_releases: true,
    include_release_assets: true,
  });
});
