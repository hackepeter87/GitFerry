import { expect, test } from "@playwright/test";

const signerKey = `${"A".repeat(43)}=`;
const archiveHash = "a".repeat(64);
const initialTrust = {
  signers: [{ key_id: "key-synthetic", purpose: "provision", public_key: signerKey, status: "approved" }],
  legacy: [{ archive_sha256: archiveHash, purpose: "return" }],
};

test("manages public signer keys and exact legacy exceptions in the authenticated desktop", async ({ page }) => {
  const mutations: Array<{ path: string; body: Record<string, unknown> }> = [];
  let trust = structuredClone(initialTrust);
  await page.route("**/api/v1/auth/status", (route) => route.fulfill({ json: { bootstrapRequired: false } }));
  await page.route("**/api/v1/auth/session", (route) => route.fulfill({ json: { authenticated: true, principal: { username: "synthetic.admin", role: "admin" } } }));
  await page.route("**/api/v1/connections", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/plans", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/exports/recipients", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/exports", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/package-uploads", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/packages", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/transport-trust**", async (route) => {
    const url = new URL(route.request().url());
    if (route.request().method() === "GET") return route.fulfill({ json: trust });
    const body = route.request().postDataJSON() as Record<string, unknown>;
    mutations.push({ path: url.pathname, body });
    if (url.pathname.endsWith("/revoke")) trust = { ...trust, signers: trust.signers.map((item) => ({ ...item, status: "revoked" })) };
    else if (url.pathname.endsWith("/legacy")) trust = { ...trust, legacy: [...trust.legacy, body as { archive_sha256: string; purpose: "provision" | "return" }] };
    else trust = { ...trust, signers: [...trust.signers, { key_id: "key-added", public_key: signerKey, status: "approved", purpose: body.purpose as "provision" | "return" }] };
    return route.fulfill({ status: 204 });
  });

  await page.goto("/");
  await page.getByRole("button", { name: "Manage transport trust" }).click();
  await expect(page.getByRole("heading", { name: "Transport trust" })).toBeVisible();
  await expect(page.getByText("key-synthetic", { exact: true })).toBeVisible();
  await expect(page.getByText(archiveHash)).toBeVisible();
  await expect(page.getByLabel("Raw Ed25519 public key (base64)")).toBeVisible();
  await expect(page.getByLabel(/private signing key|token/i)).toHaveCount(0);

  await page.getByLabel("Package purpose").selectOption("return");
  await page.getByLabel("Raw Ed25519 public key (base64)").fill(signerKey);
  await page.getByRole("button", { name: "Add signer" }).click();
  await expect(page.getByRole("status")).toContainText("Public signer key added");
  expect(mutations[0]).toEqual({ path: "/api/v1/transport-trust/signers", body: { purpose: "return", public_key: signerKey } });

  await page.getByLabel("Exact archive SHA-256").fill("B".repeat(64));
  await page.getByRole("button", { name: "Add archive exception" }).click();
  await expect(page.getByRole("status")).toContainText("Legacy archive exception added");
  expect(mutations[1]).toEqual({ path: "/api/v1/transport-trust/legacy", body: { purpose: "return", archive_sha256: "b".repeat(64) } });

  page.once("dialog", (dialog) => dialog.accept());
  await page.getByRole("button", { name: "Revoke key-synthetic" }).click();
  await expect(page.getByText("· provision · revoked", { exact: true })).toBeVisible();
  expect(mutations[2]).toEqual({ path: "/api/v1/transport-trust/signers/key-synthetic/revoke", body: { purpose: "provision" } });
});

test("explains malformed signer keys and archive digests", async ({ page }) => {
  await page.route("**/api/v1/auth/status", (route) => route.fulfill({ json: { bootstrapRequired: false } }));
  await page.route("**/api/v1/auth/session", (route) => route.fulfill({ json: { authenticated: true, principal: { username: "synthetic.admin", role: "admin" } } }));
  await page.route("**/api/v1/connections", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/plans", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/exports/recipients", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/exports", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/package-uploads", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/packages", (route) => route.fulfill({ json: [] }));
  await page.route("**/api/v1/transport-trust", (route) => route.fulfill({ json: { signers: [], legacy: [] } }));
  await page.goto("/");
  await page.getByRole("button", { name: "Manage transport trust" }).click();
  await page.getByRole("button", { name: "Add signer" }).click();
  await expect(page.getByRole("alert")).toContainText("base64 encoded raw Ed25519 public key");
  await page.getByRole("button", { name: "Add archive exception" }).click();
  await expect(page.getByRole("alert")).toContainText("64 hexadecimal characters");
});
