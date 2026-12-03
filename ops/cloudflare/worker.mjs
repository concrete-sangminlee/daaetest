const workflowDispatchUrl =
  "https://api.github.com/repos/concrete-sangminlee/daaetest/actions/workflows/architecture_snu_notify.yml/dispatches";

export async function dispatchNotifier(token, { dryRun = false } = {}) {
  if (!token) {
    throw new Error("GITHUB_ACTIONS_TOKEN is missing");
  }

  const response = await fetch(workflowDispatchUrl, {
    method: "POST",
    headers: {
      Accept: "application/vnd.github+json",
      Authorization: `Bearer ${token}`,
      "Content-Type": "application/json",
      "User-Agent": "daaetest-notifier-scheduler",
      "X-GitHub-Api-Version": "2022-11-28",
    },
    body: JSON.stringify({
      ref: "main",
      inputs: { ping: false, test_post: false, dry_run: dryRun },
    }),
    signal: AbortSignal.timeout(15_000),
  });

  if (!response.ok) {
    throw new Error(`GitHub workflow dispatch failed (HTTP ${response.status})`);
  }
}

export default {
  async scheduled(_event, env) {
    await dispatchNotifier(env.GITHUB_ACTIONS_TOKEN);
  },
};
