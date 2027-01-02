"use strict";

const { readFileSync } = require("node:fs");

const validLogin = (login) => typeof login === "string" && /^[a-z0-9][a-z0-9-]{0,38}$/i.test(login);

function eligible(issue) {
  return issue.state === "open" && !issue.locked && !issue.pull_request &&
    issue.labels.some(({ name }) => name === "help wanted");
}

async function handleIssueComment(event, request) {
  const { issue, comment, sender } = event;
  const command = comment?.body;
  const login = sender?.login;
  if (
    event.action !== "created" || issue?.pull_request || issue?.state !== "open" ||
    !Number.isSafeInteger(issue?.number) || issue.number < 1 || sender?.type !== "User" ||
    !Number.isSafeInteger(sender.id) || sender.id < 1 || sender.id !== comment?.user?.id ||
    !validLogin(login) ||
    !["/claim", "/release"].includes(command)
  ) return "ignored";

  const path = `/issues/${issue.number}`;
  const current = await request("GET", path);
  if (!eligible(current)) return "ignored";

  const assignedToActor = ({ id }) => id === sender.id;
  const actorAssignment = current.assignees.find(assignedToActor);
  const reply = (body) => request("POST", `${path}/comments`, { body });
  if (command === "/claim") {
    if (actorAssignment) return "unchanged";
    if (current.assignees.length > 0) {
      await reply("This issue is already assigned. Please coordinate with its assignee or choose another available issue.");
      return "occupied";
    }
    const account = await request("GET", `/user/${sender.id}`);
    if (account.id !== sender.id || account.type !== "User" || !validLogin(account.login)) {
      await reply("GitHub could not verify the current account for this claim. A maintainer can help.");
      return "account-unverified";
    }
    const updated = await request("POST", `${path}/assignees`, { assignees: [account.login] });
    if (!updated.assignees.some(assignedToActor)) {
      await reply("GitHub did not add the assignment. A maintainer can help with this claim.");
      return "assignment-refused";
    }
    if (!eligible(updated) || updated.assignees.length > 1) {
      await reply("The issue's availability or assignment changed during the claim. Please coordinate with a maintainer before starting work.");
      return "claim-conflict";
    }
    return "claimed";
  }

  if (!actorAssignment || !validLogin(actorAssignment.login)) return "unchanged";
  const updated = await request("DELETE", `${path}/assignees`, { assignees: [actorAssignment.login] });
  if (updated.assignees.some(assignedToActor)) {
    await reply("GitHub did not remove the assignment. A maintainer can help release it.");
    return "release-refused";
  }
  return "released";
}

async function main() {
  const env = process.env;
  const repository = env.GITHUB_REPOSITORY;
  if (!/^[\w.-]+\/[\w.-]+$/.test(repository ?? "") || !env.GH_TOKEN || !env.GITHUB_API_URL) {
    throw new Error("Missing GitHub workflow context");
  }
  const event = JSON.parse(readFileSync(env.GITHUB_EVENT_PATH, "utf8"));
  if (event.repository?.full_name !== repository) throw new Error("Event repository differs from workflow repository");
  const outcome = await handleIssueComment(event, async (method, path, body) => {
    const scope = path.startsWith("/user/") ? path : `/repos/${repository}${path}`;
    const url = `${env.GITHUB_API_URL}${scope}`;
    const response = await fetch(url, {
      method,
      headers: {
        Accept: "application/vnd.github+json",
        Authorization: `Bearer ${env.GH_TOKEN}`,
        "Content-Type": "application/json",
        "X-GitHub-Api-Version": "2022-11-28",
      },
      body: body === undefined ? undefined : JSON.stringify(body),
      redirect: "error",
      signal: AbortSignal.timeout(10_000),
    });
    if (!response.ok) throw new Error(`GitHub issue API failed with HTTP ${response.status}`);
    return response.json();
  });
  console.log(`Issue assignment: ${outcome}`);
}

if (require.main === module) {
  main().catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
}

module.exports = { handleIssueComment };
