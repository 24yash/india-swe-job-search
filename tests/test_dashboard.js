// Dashboard marks test: runs the page script against a stubbed page. Usage: node tests/test_dashboard.js <path to the job-search folder>
// Marks must not leak between same-titled live roles; a group keeps a mark made on any of its links; a single repost inherits.
const fs = require("fs");
const html = fs.readFileSync(require("path").join(process.argv[2] || ".", "dashboard_template.html"), "utf8");
let script = html.match(/<script>([\s\S]*)<\/script>/)[1];
const J = (url, extra = {}) => ({ kind: "shortlist", url, company: "Cisco", type: "t", title: "Software Engineer", location: "Bengaluru", city: "Bengaluru", exp: "1+ yrs", expSnippet: "", pay: "", payConf: "Strong evidence", payLpa: 25, stack: "", gaps: "", score: 70, posted: "2026-11-20", source: "company", reqs: 1, otherLinks: [], breakdown: "", isNew: false, expBand: "", sweet: false, family: "core", inLatest: true, lastSeen: "2026-11-29", ...extra });
const data = { generated: "2026-11-29", companies: [], jobs: [
  J("a"), J("b"),                                             // two live roles with the same company, title and place
  J("range", { pay: "15–30 (Overlap: JD)", payConf: "Overlap", payLpa: 15 }),
  J("head", { title: "SDE", otherLinks: ["folded"] }),         // a group whose earlier head ("folded") was marked
  J("gone", { title: "Backend Engineer", inLatest: false }),   // closed posting that was marked …
  J("repost", { title: "Backend Engineer" }),                  // … and its single repost
  J("lookalike", { title: "Platform Engineer" }),
  J("split-repost", { title: "Data Engineer" }),
], peerLiveJobs: [
  ["Cisco", "Platform Engineer", "Bengaluru", "peer"],
  ["Cisco", "Data Engineer", "Bengaluru", "peer-data"],
] };
script = script.replace("/*__DATA__*/null", JSON.stringify(data));
const store = { "jobsearch.marks.v1": JSON.stringify({ folded: { status: "Applied", comment: "", updated: "2026-11-20" }, gone: { status: "Interviewing", comment: "", key: "cisco|backend engineer|bengaluru", updated: "2026-11-21" } }) };
const savedMarks = JSON.parse(store["jobsearch.marks.v1"]);
savedMarks.peer = { status: "Applied", key: "cisco|platform engineer|bengaluru" };
savedMarks["data-gone"] = { status: "Interviewing", key: "cisco|data engineer|bengaluru" };
store["jobsearch.marks.v1"] = JSON.stringify(savedMarks);
const el = () => new Proxy({ style: {}, dataset: {}, options: [], value: "", checked: false, hidden: false, classList: { add() {}, remove() {} }, addEventListener() {}, add() {}, querySelectorAll: () => [], querySelector: () => null, closest: () => null }, { get: (t, k) => k in t ? t[k] : (typeof k === "string" && k.startsWith("inner") ? "" : undefined), set: (t, k, v) => (t[k] = v, true) });
const els = {};
global.document = { getElementById: id => els[id] || (els[id] = el()), querySelectorAll: () => [], createElement: () => el() };
global.localStorage = { getItem: k => store[k] ?? null, setItem: (k, v) => { store[k] = v; }, removeItem: k => { delete store[k]; } };
global.Option = function (t, v) { this.text = t; this.value = v; }; global.location = { hash: "" }; global.history = { replaceState() {} }; global.alert = () => {};
const overlap = new Function(script + `; $("pay").value = "Overlap"; return [jobRows().rows.map(j => j.url), renderJobs()];`)();
require("node:assert/strict").deepEqual(overlap[0], ["range"]);
require("node:assert/strict").match(overlap[1], /15–30 LPA/);
const split = new Function(script + "; return [mark('lookalike').status, mark('split-repost').status];")();
require("node:assert/strict").deepEqual(split, ["Not applied", "Not applied"]);
const out = new Function(script + "; setMark('a', { status: 'Applied' }); return { a: mark('a').status, b: mark('b').status, head: mark('head').status, repost: mark('repost').status, rows: jobRows().rows.map(j => j.url) };")();
const ok = out.a === "Applied" && out.b === "Not applied" && out.head === "Applied" && out.repost === "Interviewing" && !out.rows.includes("gone");
console.log(ok ? "PASS" : "FAIL", JSON.stringify(out));
process.exit(ok ? 0 : 1);
