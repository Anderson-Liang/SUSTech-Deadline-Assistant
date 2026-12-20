import assert from "node:assert/strict";
import test from "node:test";
import worker, { tick } from "./worker.mjs";

const start = Date.parse("2026-12-20T15:07:00Z");
const ten = 600000;
const env = { GH_TOKEN: "fake-secret", SYNC_MODE: "preview", GH_REPOSITORY: "student/my-ddl" };
const target = { private: true, visibility: "private", default_branch: "main", full_name: env.GH_REPOSITORY };
const apply = { ...env, SYNC_MODE: "apply" };
const run = { display_title: "DDL Cloudflare apply", status: "completed", conclusion: "success" };
const event = { scheduledTime: start };
const retry = { scheduledTime: start + ten };

function mock(runs = [], status = 204) {
  const posts = [];
  async function request(url, options) {
    const u = new URL(url);
    assert.equal(u.origin, "https://api.github.com");
    assert.equal(options.headers.Authorization, "Bearer fake-secret");
    assert.equal(options.redirect, "manual");
    if (u.pathname === "/repos/student/my-ddl" && !options.method) return Response.json(target);
    const base = "/repos/student/my-ddl/actions/workflows/ddl-sync.yml/";
    if (options.method === "POST") {
      assert.equal(u.pathname, base + "dispatches");
      posts.push(JSON.parse(options.body));
      return new Response(null, { status });
    }
    assert.equal(u.pathname, base + "runs");
    assert.equal(u.searchParams.get("event"), "workflow_dispatch");
    assert.equal(u.searchParams.get("branch"), "main");
    assert.equal(u.searchParams.get("created"), ">=2026-12-20T15:07:00Z");
    return Response.json({ workflow_runs: runs, total_count: runs.length });
  }
  return { request, posts };
}

test("no public endpoint, preview dispatch never requests writes", async () => {
  assert.equal(worker.fetch, undefined);
  const { request, posts } = mock();
  assert.equal(await tick(event, env, request, start), "dispatch accepted");
  assert.deepEqual(posts, [{ ref: "main", inputs: { cloudflare: true, apply: false } }]);
});

test("retry recovers a missing dispatch even with manual and preview runs", async () => {
  const { request, posts } = mock([{ display_title: "DDL manual" }, { display_title: "DDL Cloudflare preview" }], 200);
  await tick(retry, apply, request, start + ten);
  assert.deepEqual(posts, [{ ref: "main", inputs: { cloudflare: true, apply: true } }]);
});

test("lost response, queued and completed runs never cause blind retries", async () => {
  const runs = [];
  const { request, posts } = mock(runs);
  await assert.rejects(tick(event, apply, async (...args) => {
    const response = await request(...args);
    if (posts.length) throw new Error("timeout");
    return response;
  }, start), /timeout/);
  for (const status of ["queued", "in_progress", "completed"]) {
    runs[0] = { ...run, status };
    assert.equal(await tick(retry, apply, request, start + ten), "already dispatched");
  }
  assert.equal(posts.length, 1);
});

test("failed, skipped or cancelled runs fail the check without replaying calendar writes", async () => {
  for (const conclusion of ["failure", "skipped", "cancelled"]) {
    const { request, posts } = mock([{ ...run, conclusion }]);
    await assert.rejects(tick(retry, apply, request, start + ten), /did not succeed/);
    assert.equal(posts.length, 0);
  }
});

test("no dispatch with bad configuration, stale event, or unreadable history", async () => {
  const { request, posts } = mock();
  for (const bad of [{}, { ...env, SYNC_MODE: "true" }]) {
    await assert.rejects(tick(event, bad, request, start), /configuration/);
  }
  assert.equal(await tick(event, apply, request, start + 3 * ten), "expired");
  await assert.rejects(tick(event, apply, url => Response.json(url.includes("/runs?") ?
    { total_count: 101, workflow_runs: [] } : target), start), /Incomplete/);
  await assert.rejects(tick(event, apply, () => new Response("sensitive", { status: 403 }), start), /^Error: GitHub GET HTTP 403$/);
  assert.equal(posts.length, 0);
});

test("reject invalid paths before sending the token, and refuse public or renamed targets", async () => {
  for (const repo of [undefined, "", "a/..", "a/.", "a/b?x", "a/b/c", "https://example.invalid"]) {
    await assert.rejects(tick(event, { ...apply, GH_REPOSITORY: repo }, assert.fail, start), /configuration/);
  }
  for (const change of [{ private: false }, { visibility: "public" }, { default_branch: "dev" }, { full_name: "x/y" }]) {
    let requests = 0;
    await assert.rejects(tick(event, apply, () => {
      requests++;
      return Response.json({ ...target, ...change });
    }, start), /private repository/);
    assert.equal(requests, 1);
  }
});

test("dispatch API failure is surfaced without secret or response body", async () => {
  const { request } = mock([], 422);
  await assert.rejects(tick(event, apply, request, start), /^Error: GitHub POST HTTP 422$/);
});
