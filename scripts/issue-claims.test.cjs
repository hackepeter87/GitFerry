"use strict";

const assert = require("node:assert/strict");
const { spawn } = require("node:child_process");
const { mkdtemp, rm, writeFile } = require("node:fs/promises");
const { createServer } = require("node:http");
const { tmpdir } = require("node:os");
const { join } = require("node:path");
const { test } = require("node:test");
const { handleIssueComment } = require("./issue-claims.cjs");

const actor = { id: 33, login: "new-contributor", type: "User" };
const owner = { id: 12, login: "maintainer" };

function event(body, changes = {}) {
  return {
    action: "created", issue: { number: 12, state: "open" },
    sender: actor, comment: { body, user: actor }, ...changes,
  };
}

function fixture(changes = {}, refuse = false, account = actor) {
  const issue = { state: "open", labels: [{ name: "help wanted" }], assignees: [], ...changes };
  const calls = [];
  const request = async (method, path, body) => {
    calls.push({ method, path, body });
    if (path === "/issues/12" && method === "GET") return issue;
    if (path === "/user/33" && method === "GET") return account;
    if (path === "/issues/12/comments" && method === "POST") return {};
    assert.equal(path, "/issues/12/assignees");
    const expected = method === "POST" ? account : issue.assignees.find(({ id }) => id === actor.id);
    assert.deepEqual(body, { assignees: [expected.login] });
    if (!refuse && method === "POST") issue.assignees.push(account);
    if (!refuse && method === "DELETE") {
      issue.assignees = issue.assignees.filter(({ id }) => id !== actor.id);
    }
    return issue;
  };
  return { issue, calls, request };
}

test("claim assigns only the external commenter, repeated claim writes once", async () => {
  const { issue, calls, request } = fixture();
  assert.equal(await handleIssueComment(event("/claim"), request), "claimed");
  assert.equal(await handleIssueComment(event("/claim"), request), "unchanged");
  assert.deepEqual(issue.assignees, [actor]);
  assert.equal(calls.filter(({ method }) => method === "POST").length, 1);
});

test("rejects edited comments, compound text, bots, PRs and mismatched identities", async () => {
  const { calls, request } = fixture();
  for (const input of [
    event("/claim", { action: "edited" }), event("/claim\n/release"), event(" /claim"),
    event("/release @maintainer"), event("/claim", { sender: { ...actor, type: "Bot" } }),
    event("/claim", { issue: { number: 12, state: "open", pull_request: {} } }),
    event("/claim", { sender: { ...actor, id: 44 } }),
  ]) assert.equal(await handleIssueComment(input, request), "ignored");
  assert.deepEqual(calls, []);
});

test("checks live label, lock and issue state before writes", async () => {
  for (const overrides of [{ labels: [] }, { locked: true }, { state: "closed" }]) {
    const { calls, request } = fixture(overrides);
    assert.equal(await handleIssueComment(event("/claim"), request), "ignored");
    assert.deepEqual(calls.map(({ method }) => method), ["GET"]);
  }
});

test("an assigned issue is not taken over and a release only removes the actor", async () => {
  const { issue, calls, request } = fixture({ assignees: [owner] });
  assert.equal(await handleIssueComment(event("/claim"), request), "occupied");
  assert.equal(await handleIssueComment(event("/release"), request), "unchanged");
  assert.deepEqual(issue.assignees, [owner]);
  assert.equal(calls.some(({ path }) => path.endsWith("/assignees")), false);

  issue.assignees.push(actor);
  assert.equal(await handleIssueComment(event("/release"), request), "released");
  assert.deepEqual(issue.assignees, [owner]);
});

test("matches durable assignee ID and resolves a renamed account before claim", async () => {
  const renamed = { ...actor, login: "renamed-contributor" };
  const reused = { ...actor, id: 44 };
  const { issue, calls, request } = fixture({ assignees: [reused] }, false, renamed);
  assert.equal(await handleIssueComment(event("/release"), request), "unchanged");
  assert.deepEqual(issue.assignees, [reused]);
  assert.equal(calls.some(({ method }) => method === "DELETE"), false);
  issue.assignees = [];
  assert.equal(await handleIssueComment(event("/claim"), request), "claimed");
  assert.deepEqual(issue.assignees, [renamed]);
  assert.equal(await handleIssueComment(event("/release"), request), "released");
  assert.equal(await handleIssueComment(event("/release"), request), "unchanged");
  assert.equal(calls.filter(({ method }) => method === "DELETE").length, 1);
  assert.deepEqual(issue.assignees, []);
});

test("refuses an unverified current account without attempting assignment", async () => {
  const { issue, calls, request } = fixture({}, false, { ...actor, id: 44 });
  assert.equal(await handleIssueComment(event("/claim"), request), "account-unverified");
  assert.deepEqual(issue.assignees, []);
  assert.equal(calls.some(({ path }) => path.endsWith("/assignees")), false);
});

test("validates GitHub's mutation result and reports a refused assignment", async () => {
  const { issue, calls, request } = fixture({}, true);
  assert.equal(await handleIssueComment(event("/claim"), request), "assignment-refused");
  assert.deepEqual(issue.assignees, []);
  assert.match(calls.at(-1).body.body, /did not add the assignment/);
});

test("reports when GitHub does not remove an assignment", async () => {
  const { issue, calls, request } = fixture({ assignees: [actor] }, true);
  assert.equal(await handleIssueComment(event("/release"), request), "release-refused");
  assert.deepEqual(issue.assignees, [actor]);
  assert.match(calls.at(-1).body.body, /did not remove the assignment/);
});

test("reports a conflict if a maintainer changes availability during a claim", async () => {
  for (const change of [(issue) => { issue.locked = true; }, (issue) => { issue.assignees.push(owner); }]) {
    const { issue, calls, request } = fixture();
    const changedRequest = async (method, path, body) => {
      const response = await request(method, path, body);
      if (method === "POST" && path.endsWith("/assignees")) change(issue);
      return response;
    };
    assert.equal(await handleIssueComment(event("/claim"), changedRequest), "claim-conflict");
    assert.match(calls.at(-1).body.body, /changed during the claim/);
    assert.equal(calls.some(({ method }) => method === "DELETE"), false);
  }
});

test("the workflow entry point reads the event file and uses the scoped issue API", async (t) => {
  const dir = await mkdtemp(join(tmpdir(), "gitferry-claim-"));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const eventPath = join(dir, "event.json");
  const repository = "synthetic/GitFerry";
  await writeFile(eventPath, JSON.stringify({ ...event("/claim"), repository: { full_name: repository } }));
  const calls = [];
  const server = createServer(async (req, res) => {
    const chunks = [];
    for await (const chunk of req) chunks.push(chunk);
    const body = Buffer.concat(chunks).toString();
    calls.push({ method: req.method, url: req.url, body, authenticated: req.headers.authorization === "Bearer synthetic" });
    res.setHeader("content-type", "application/json");
    if (req.url === "/user/33") {
      res.end(JSON.stringify(actor));
      return;
    }
    res.end(JSON.stringify({
      assignees: req.method === "GET" ? [] : [actor], labels: [{ name: "help wanted" }], state: "open",
    }));
  });
  t.after(() => server.close());
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  const child = spawn(process.execPath, [join(__dirname, "issue-claims.cjs")], {
    env: {
      GITHUB_REPOSITORY: repository, GITHUB_EVENT_PATH: eventPath,
      GITHUB_API_URL: `http://127.0.0.1:${server.address().port}`, GH_TOKEN: "synthetic",
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let output = "";
  child.stdout.on("data", (value) => { output += value; });
  child.stderr.on("data", (value) => { output += value; });
  const code = await new Promise((resolve, reject) => {
    child.once("error", reject);
    child.once("close", resolve);
  });
  assert.equal(code, 0, output);
  assert.match(output, /Issue assignment: claimed/);
  assert.deepEqual(calls, [
    { method: "GET", url: `/repos/${repository}/issues/12`, body: "", authenticated: true },
    { method: "GET", url: "/user/33", body: "", authenticated: true },
    { method: "POST", url: `/repos/${repository}/issues/12/assignees`, body: '{"assignees":["new-contributor"]}', authenticated: true },
  ]);
});
