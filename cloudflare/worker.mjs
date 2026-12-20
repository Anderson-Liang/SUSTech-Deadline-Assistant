// GitHub is the run ledger. A lost POST response must not cause a blind retry.
export async function tick(event, env, request = fetch, now = Date.now()) {
  const { SYNC_MODE: mode, GH_TOKEN: token, GH_REPOSITORY: repo } = env;
  if (!token || !["preview", "apply"].includes(mode) || typeof repo !== "string" ||
      !/^[a-zA-Z0-9-]+\/[a-zA-Z0-9_.-]+$/.test(repo) || /\/\.{1,2}$/.test(repo)) {
    throw new Error("Invalid scheduler configuration");
  }
  const base = "https://api.github.com/repos/" + repo;
  const workflow = "/actions/workflows/ddl-sync.yml";
  const slot = new Date(event.scheduledTime);
  if (![7, 17].includes(slot.getUTCMinutes())) throw new Error("Unexpected cron slot");
  slot.setUTCMinutes(7, 0, 0);
  if (now < slot.getTime() || now - slot.getTime() >= 30 * 60000) return "expired";

  const headers = {
    Authorization: "Bearer " + token,
    Accept: "application/vnd.github+json",
    "User-Agent": "sustech-ddl-scheduler",
    "X-GitHub-Api-Version": "2022-11-28",
    "Content-Type": "application/json",
  };
  async function github(path, options = {}) {
    const response = await request(base + path, {
      ...options, headers, redirect: "manual", signal: AbortSignal.timeout(15000),
    });
    if (!response.ok) throw new Error("GitHub " + (options.method || "GET") + " HTTP " + response.status);
    return response;
  }

  const target = await (await github("")).json();
  if (target.private !== true || target.visibility !== "private" || target.default_branch !== "main" ||
      target.full_name?.toLowerCase() !== repo.toLowerCase()) {
    throw new Error("Expected the configured private repository with main as default branch");
  }
  const query = new URLSearchParams({
    event: "workflow_dispatch", branch: "main", per_page: "100",
    created: ">=" + slot.toISOString().replace(".000Z", "Z"),
  });
  const { workflow_runs: runs, total_count: count } = await (await github(workflow + "/runs?" + query)).json();
  if (!Array.isArray(runs) || count !== runs.length) throw new Error("Incomplete run history");
  const previous = runs.find(run => run.display_title === "DDL Cloudflare " + mode);
  if (previous) {
    if (previous.status === "completed" && previous.conclusion !== "success") {
      throw new Error("Cloudflare dispatch did not succeed. Inspect GitHub Actions");
    }
    return "already dispatched";
  }

  await github(workflow + "/dispatches", {
    method: "POST",
    body: JSON.stringify({ ref: "main", inputs: { cloudflare: true, apply: mode === "apply" } }),
  });
  return "dispatch accepted";
}

export default {
  async scheduled(event, env) {
    console.log("DDL", env.SYNC_MODE, await tick(event, env));
  },
};
