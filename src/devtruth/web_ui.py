"""Light local read-only Web GUI for `devtruth` (127.0.0.1, stdlib, no database, no npm).

Serves one self-contained HTML page and a few read-only JSON endpoints on top of the same
services the CLI uses (`collect_status_payload` and `audit_report`).
"""

from __future__ import annotations

import json
import urllib.parse
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from devtruth.cli import collect_status_payload
from devtruth.report_audit import audit_report
from devtruth.work_items import collect_work_items

HTML_PAGE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>devtruth: what the agents really did</title>
  <style>
    :root {
      --bg: #0d1117; --panel: #161b22; --border: #30363d;
      --text: #e6edf3; --muted: #8b949e;
      --green: #3fb950; --yellow: #d29922; --red: #f85149; --blue: #58a6ff;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; font-family: ui-sans-serif, system-ui, -apple-system, sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.5;
    }
    header {
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 12px; padding: 16px 24px; border-bottom: 1px solid var(--border);
      background: var(--panel);
    }
    header h1 { margin: 0; font-size: 18px; letter-spacing: 0.3px; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .muted { color: var(--muted); font-size: 13px; }
    main { max-width: 1180px; margin: 0 auto; padding: 20px 24px 48px; display: grid; gap: 18px;
           grid-template-columns: minmax(0, 1fr); overflow-wrap: anywhere; }
    .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 12px; }
    .card, .panel {
      background: var(--panel); border: 1px solid var(--border); border-radius: 8px; padding: 14px 16px;
    }
    .card .label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.5px; }
    .card .value { font-size: 24px; font-weight: 700; margin-top: 4px; }
    .panel h2 { margin: 0 0 12px; font-size: 15px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center;
                justify-content: space-between; }
    #branchesBox { overflow-x: auto; }  /* a wide table scrolls by itself, not the whole page */
    #branchesBox table { overflow-wrap: normal; }
    button, select, input {
      background: #0d1117; color: var(--text); border: 1px solid var(--border);
      border-radius: 6px; padding: 7px 12px; font-size: 13px;
    }
    button { cursor: pointer; background: #21262d; font-weight: 600; }
    button:hover { border-color: var(--blue); }
    .btn-primary { background: #1f6feb; border-color: #388bfd; color: #fff; }
    .badge {
      display: inline-block; padding: 2px 8px; border-radius: 999px;
      font-size: 12px; font-weight: 600; border: 1px solid transparent;
    }
    .ok { color: var(--green); border-color: rgba(63,185,80,.4); background: rgba(63,185,80,.1); }
    .warn { color: var(--yellow); border-color: rgba(210,153,34,.4); background: rgba(210,153,34,.1); }
    .fail { color: var(--red); border-color: rgba(248,81,73,.4); background: rgba(248,81,73,.1); }
    .neutral { color: var(--muted); border-color: var(--border); background: rgba(139,148,158,.1); }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
    th { color: var(--muted); font-weight: 600; font-size: 12px; text-transform: uppercase; }
    .row-controls { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
    .row-controls select, .row-controls input { flex: 1; min-width: 220px; }
    ul.clean { list-style: none; padding: 0; margin: 0; display: grid; gap: 4px; }
    ul.clean li { font-size: 13px; padding: 4px 8px; border-radius: 4px; background: #0d1117; }
    .work-grid { display: grid; gap: 12px; }
    .work-card {
      background: #0d1117; border: 1px solid var(--border); border-left: 4px solid var(--border);
      border-radius: 8px; padding: 14px 16px; display: grid; gap: 10px;
    }
    .work-card.state-NEEDS_ATTENTION { border-left-color: var(--red); }
    .work-card.state-READY_FOR_REVIEW { border-left-color: var(--green); }
    .work-card.state-IN_PROGRESS { border-left-color: var(--yellow); }
    .work-card.state-LONG_LIVED { border-left-color: var(--muted); opacity: .75; }
    .work-card.state-TRANSFERRED { border-left-color: var(--blue); opacity: .88; }
    .work-card.state-MERGED { border-left-color: var(--blue); opacity: .85; }
    .sum-box { border-top: 1px dashed var(--border); padding-top: 10px; display: grid; gap: 8px; }
    .sum-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
    .sum-out { white-space: pre-wrap; font-size: 13px; background: #010409; border: 1px solid var(--border);
      border-radius: 6px; padding: 10px 12px; max-height: 420px; overflow: auto; }
    .sum-md { white-space: normal; line-height: 1.55; }
    .sum-md h4 { margin: 12px 0 4px; font-size: 14px; color: var(--blue); }
    .sum-md p { margin: 4px 0; }
    .sum-md ul { margin: 4px 0 4px 18px; padding: 0; }
    .sum-md li { margin: 3px 0; }
    .sum-md code { background: #161b22; border: 1px solid var(--border); border-radius: 4px; padding: 0 4px; font-size: 12px; }
    .sum-problems { color: var(--yellow); font-size: 12px; }
    .sum-ok { color: var(--green); font-size: 12px; }
    .work-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }
    .work-title { font-size: 15px; font-weight: 700; }
    .verdict-bar {
      background: rgba(88,166,255,.08); border: 1px solid rgba(88,166,255,.25);
      border-radius: 6px; padding: 8px 10px; font-size: 13px; color: var(--text);
    }
    .meta-grid { display: grid; grid-template-columns: 115px minmax(0, 1fr); gap: 5px 12px; font-size: 13px; }
    .meta-k { color: var(--muted); font-weight: 600; }
    .filters { display: flex; flex-wrap: wrap; gap: 6px; }
    .filters button.active { background: #1f6feb; border-color: #388bfd; color: #fff; }
    details summary { cursor: pointer; color: var(--blue); font-size: 12px; margin-top: 4px; }
    pre {
      margin: 8px 0 0; padding: 10px; background: #0d1117; border: 1px solid var(--border);
      border-radius: 6px; overflow-x: auto; font-size: 12px; max-height: 220px;
    }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>devtruth <span class="muted" id="repoPath">loading...</span></h1>
      <div class="muted" id="headLine"></div>
    </div>
    <div style="display:flex; gap:8px; align-items:center;">
      <span class="muted" id="observedAt"></span>
      <button class="btn-primary" id="refreshBtn">Refresh</button>
    </div>
  </header>

  <main>
    <section class="cards" id="cards"></section>

    <section class="panel">
      <h2>
        <span>What was really done (Task + Git + Worktree + Report)</span>
        <span class="filters" id="workFilters">
          <button data-filter="ALL" class="active">All</button>
          <button data-filter="NEEDS_ATTENTION">Needs attention</button>
          <button data-filter="READY_FOR_REVIEW">Ready for review</button>
          <button data-filter="IN_PROGRESS">In progress</button>
          <button data-filter="TRANSFERRED">Transferred</button>
          <button data-filter="MERGED">Merged</button>
          <button data-filter="LONG_LIVED">Long-lived</button>
        </span>
      </h2>
      <div id="workItemsBox" class="work-grid"><div class="muted">Combining tasks, Git worktrees and reports...</div></div>
    </section>

    <section class="panel">
      <h2>Manual check of a single report against Git</h2>
      <div class="row-controls">
        <select id="reportSelect"><option value="">— choose a Markdown report from the repo —</option></select>
        <input id="reportInput" class="mono" placeholder="or enter a relative path (e.g. agent_reports/task.md)" />
        <input id="baseInput" class="mono" style="max-width:160px; flex:0;" placeholder="base ref (optional)" />
        <button class="btn-primary" id="auditBtn">Check report</button>
      </div>
      <div id="auditResult" class="muted">Choose a report to mechanically check its commits and files against Git.</div>
    </section>

    <section class="panel">
      <h2>Local branches and mechanical conflicts (git merge-tree)</h2>
      <div id="branchesBox"></div>
    </section>

    <section class="panel">
      <h2>Uncommitted changes in the working tree</h2>
      <div id="dirtyBox"></div>
    </section>

    <section class="panel">
      <h2>Latest verify stamp</h2>
      <div id="verifyBox"></div>
    </section>

    <section class="panel">
      <h2>Last 10 commits</h2>
      <div id="commitsBox"></div>
    </section>
  </main>

  <script>
    const esc = (s) => String(s ?? "").replace(/[&<>"']/g, m => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[m]));
    const badge = (text, cls) => `<span class="badge ${cls}">${esc(text)}</span>`;
    const ageFmt = (s) => {
      if (s == null) return "—";
      if (s < 60) return s + "s";
      if (s < 3600) return Math.floor(s/60) + "m";
      if (s < 86400) return Math.floor(s/3600) + "h";
      return Math.floor(s/86400) + "d";
    };

    async function loadStatus() {
      const res = await fetch("/api/status");
      const data = await res.json();
      const st = data.state;
      document.getElementById("repoPath").textContent = data.repo_path;
      document.getElementById("observedAt").textContent = "Observed: " + new Date(st.observed_at).toLocaleTimeString();

      if (!st.observation_ok) {
        document.getElementById("headLine").innerHTML = badge("OBSERVATION_FAILED", "fail") + " " + esc(st.observation_error);
        return;
      }

      document.getElementById("headLine").innerHTML =
        `Branch <span class="mono">${esc(st.branch || "(detached)")}</span> @ <span class="mono">${esc(st.short_sha)}</span> · ` +
        esc(st.head_subject || "") + ` <span class="muted">(${esc(st.head_author || "—")}, ${ageFmt(st.head_age_seconds)} ago)</span>`;

      const vf = data.verify.freshness;
      const vfCls = vf === "FRESH_PASS" ? "ok" : (vf === "STALE" ? "warn" : (vf === "UNVERIFIED" ? "neutral" : "fail"));
      const confCount = data.summary.conflict_branch_count;

      document.getElementById("cards").innerHTML = `
        <div class="card"><div class="label">Working tree</div><div class="value">${st.dirty_count === 0 ? badge("CLEAN", "ok") : badge(st.dirty_count + " dirty", "warn")}</div></div>
        <div class="card"><div class="label">Mechanical conflicts</div><div class="value">${confCount === 0 ? badge("0 conflicts", "ok") : badge(confCount + " branch(es) in conflict", "fail")}</div></div>
        <div class="card"><div class="label">Verify stamp</div><div class="value">${badge(vf, vfCls)}</div></div>
        <div class="card"><div class="label">Worktrees / Branches</div><div class="value">${data.summary.worktree_count} / ${data.summary.branch_count}</div></div>
      `;

      // Branches table
      if (!data.branches.length) {
        document.getElementById("branchesBox").innerHTML = `<div class="muted">No local branches.</div>`;
      } else {
        const rows = data.branches.map(b => {
          const out = (b.merge_vs_default || {}).outcome || "—";
          const cls = out === "NO_CONFLICT" ? "ok" : (out === "CONFLICT" ? "fail" : (out === "UNKNOWN" ? "warn" : "neutral"));
          const cpaths = ((b.merge_vs_default || {}).conflicted_paths || [])
            .map(p => `<div class="mono" style="color:var(--red);font-size:12px;">CONFLICT: ${esc(p)}</div>`).join("");
          return `<tr>
            <td class="mono">${esc(b.name)}${b.is_default ? " " + badge("main", "neutral") : ""}</td>
            <td class="mono">${esc(b.short_sha)}</td>
            <td class="mono">${b.is_default ? "—" : "+" + b.ahead + " / -" + b.behind}</td>
            <td>${badge(out, cls)}${cpaths}</td>
            <td>${ageFmt(b.age_seconds)}</td>
            <td>${esc(b.subject)}</td>
          </tr>`;
        }).join("");
        document.getElementById("branchesBox").innerHTML = `<table>
          <thead><tr><th>Branch</th><th>HEAD</th><th>Ahead/Behind</th><th>Merge vs main</th><th>Age</th><th>Last commit</th></tr></thead>
          <tbody>${rows}</tbody></table>`;
      }

      // Dirty files
      const dirtyItems = [
        ...st.changed_files.map(p => `<li>${badge("M", "warn")} <span class="mono">${esc(p)}</span></li>`),
        ...st.untracked_files.map(p => `<li>${badge("?", "neutral")} <span class="mono">${esc(p)}</span></li>`)
      ];
      document.getElementById("dirtyBox").innerHTML = dirtyItems.length
        ? `<ul class="clean">${dirtyItems.join("")}</ul>`
        : `<div class="muted">The working tree is clean: no uncommitted changes.</div>`;
      if ((st.eol_only_files || []).length) {
        document.getElementById("dirtyBox").innerHTML +=
          `<div class="muted">${st.eol_only_files.length} file(s) differ only in line endings (not counted).</div>`;
      }

      // Verify stamp
      const stamp = data.verify.stamp;
      if (!stamp) {
        document.getElementById("verifyBox").innerHTML =
          `<div class="muted">${esc(data.verify.reason)}<br/>Run in a terminal: <code class="mono">devtruth verify --cmd "pytest -q"</code></div>`;
      } else {
        document.getElementById("verifyBox").innerHTML = `
          <div>${badge(vf, vfCls)} <span class="muted">${esc(data.verify.reason)}</span></div>
          <div style="margin-top:8px;font-size:13px;">
            Command: <code class="mono">${esc(stamp.command)}</code> ·
            exit=<span class="mono">${stamp.exit_code}</span> ·
            ${stamp.duration_seconds}s ·
            @ <span class="mono">${esc(stamp.short_sha)}</span>
          </div>
          ${stamp.output_tail ? `<pre class="mono">${esc(stamp.output_tail)}</pre>` : ""}
        `;
      }

      // Commits
      const crows = data.recent_commits.map(c => `<tr>
        <td class="mono">${esc(c.short_sha)}</td>
        <td>${esc(c.subject)}</td>
        <td class="muted">${esc(c.author)}</td>
        <td class="muted">${ageFmt(c.age_seconds)}</td>
      </tr>`).join("");
      document.getElementById("commitsBox").innerHTML = `<table>
        <thead><tr><th>SHA</th><th>Message</th><th>Author</th><th>Age</th></tr></thead>
        <tbody>${crows}</tbody></table>`;

      // Populate reports dropdown
      const sel = document.getElementById("reportSelect");
      const current = sel.value;
      sel.innerHTML = `<option value="">— choose a Markdown report (${data.available_reports.length}) —</option>` +
        data.available_reports.map(r => `<option value="${esc(r)}">${esc(r)}</option>`).join("");
      if (current) sel.value = current;
    }

    async function runAudit() {
      const report = document.getElementById("reportInput").value.trim() || document.getElementById("reportSelect").value;
      const base = document.getElementById("baseInput").value.trim();
      const box = document.getElementById("auditResult");
      if (!report) { box.innerHTML = `<span class="muted">Choose a report or enter its path.</span>`; return; }

      box.textContent = "Checking against Git...";
      const qs = new URLSearchParams({ path: report });
      if (base) qs.set("base", base);
      const res = await fetch("/api/check-report?" + qs.toString());
      const r = await res.json();
      if (!r.ok) {
        box.innerHTML = badge("ERROR", "fail") + " " + esc(r.error);
        return;
      }

      const vCls = r.verdict === "VERIFIED" ? "ok" : (r.verdict === "VERIFIED_WITH_WARNINGS" ? "warn" : (r.verdict === "CLAIM_MISMATCH" ? "fail" : "neutral"));
      const commitList = (r.commits || []).map(c => {
        if (!c.exists) return `<li>${badge("FAIL", "fail")} <span class="mono">${esc(c.claimed)}</span> — DOES NOT EXIST in the repo</li>`;
        if (c.on_head) return `<li>${badge("OK", "ok")} <span class="mono">${esc(c.claimed)}</span> — on HEAD (${c.files.length} files: ${esc(c.subject || "")})</li>`;
        if (c.transfer_match === "patch") return `<li>${badge("OK", "ok")} <span class="mono">${esc(c.claimed)}</span> — transferred as <span class="mono">${esc(c.transferred_as || "HEAD")}</span> (${esc(c.subject || "")})</li>`;
        if (c.transfer_match === "subject") return `<li>${badge("LIKELY", "warn")} <span class="mono">${esc(c.claimed)}</span> — likely transferred as <span class="mono">${esc(c.transferred_as || "HEAD")}</span> (same subject, patch differs)</li>`;
        return `<li>${badge("WARN", "warn")} <span class="mono">${esc(c.claimed)}</span> — not on HEAD (${esc(c.subject || "")})</li>`;
      }).join("");

      const verifiedList = (r.files_verified || []).map(f =>
        `<li>${badge("OK", "ok")} <span class="mono">${esc(f.claimed)}</span>${f.match === "suffix" ? ` → <span class="mono">${esc(f.matched_path)}</span>` : ""}</li>`
      ).join("");

      const notTouchedList = (r.files_not_touched || []).map(f =>
        f.exists_in_repo
          ? `<li>${badge("INFO", "warn")} <span class="mono">${esc(f.claimed)}</span> (exists, but was not touched in scope)</li>`
          : `<li>${badge("FAIL", "fail")} <span class="mono">${esc(f.claimed)}</span> (DOES NOT EXIST in the repo!)</li>`
      ).join("");

      const unreportedList = (r.unreported_changes || []).map(p =>
        `<li>${badge("UNREPORTED", "warn")} <span class="mono">${esc(p)}</span></li>`
      ).join("");

      box.innerHTML = `
        <div style="margin-bottom:10px;">
          ${badge(r.verdict, vCls)}
          ${r.branch ? badge("branch: " + r.branch, "neutral") : badge("BRANCH_UNKNOWN", "warn")}
          <span class="muted" style="margin-left:8px;">Scope: ${esc(r.comparison_scope)}</span>
        </div>
        ${(r.warnings || []).map(w => `<div style="color:var(--yellow);font-size:12px;margin-bottom:6px;">[WARN] ${esc(w)}</div>`).join("")}
        ${commitList ? `<h3>Commits</h3><ul class="clean">${commitList}</ul>` : ""}
        ${verifiedList ? `<h3>Confirmed files (${r.files_verified.length})</h3><ul class="clean">${verifiedList}</ul>` : ""}
        ${notTouchedList ? `<h3>Mentioned but untouched / nonexistent (${r.files_not_touched.length})</h3><ul class="clean">${notTouchedList}</ul>` : ""}
        ${unreportedList ? `<h3>Unreported changes in Git (${r.unreported_changes.length})</h3><ul class="clean">${unreportedList}</ul>` : ""}
      `;
    }

    let models = [];
    const summaries = {};   // branch -> {html}

    function summaryHtml(branch) {
      return summaries[branch] ? summaries[branch] : "";
    }

    // Minimal, safe Markdown: everything is escaped first, then only headings, lists, **bold** and `code` are converted.
    function mdLite(text) {
      const inline = (t) => t.replace(/\\*\\*(.+?)\\*\\*/g, "<b>$1</b>").replace(/`([^`]+)`/g, "<code>$1</code>");
      let html = "", inList = false;
      for (const raw of esc(text).split("\\n")) {
        const h = raw.match(/^#{1,4}\\s+(.*)/);
        const li = raw.match(/^\\s*[-*]\\s+(.*)/);
        if (li) { if (!inList) { html += "<ul>"; inList = true; } html += "<li>" + inline(li[1]) + "</li>"; continue; }
        if (inList) { html += "</ul>"; inList = false; }
        if (h) html += "<h4>" + inline(h[1]) + "</h4>";
        else if (raw.trim()) html += "<p>" + inline(raw) + "</p>";
      }
      return html + (inList ? "</ul>" : "");
    }

    function renderSummary(r) {
      const probs = (r.problems || []);
      const check = probs.length
        ? `<div class="sum-problems"><b>Mechanical summary check:</b><br>${probs.map(p => "! " + esc(p)).join("<br>")}</div>`
        : `<div class="sum-ok">Mechanical check: OK (all [F] labels exist, no invented files or commits).</div>`;
      return `<div class="muted">Model: ${esc(r.model)} · the summary interprets facts, it is not a verdict</div><div class="sum-out sum-md">${mdLite(r.summary)}</div>${check}`;
    }

    async function api(path, opts) {
      const res = await fetch(path, opts);
      const data = await res.json().catch(() => ({ok: false, error: "The response is not JSON."}));
      if (!res.ok || data.ok === false) throw new Error(data.error || ("HTTP " + res.status));
      return data;
    }

    document.getElementById("workItemsBox").addEventListener("click", async (e) => {
      const btn = e.target.closest("button[data-act]");
      if (!btn) return;
      const box = btn.closest(".sum-box");
      const branch = box.dataset.branch;
      const out = box.querySelector('[data-role="out"]');
      try {
        if (btn.dataset.act === "prove") {
          if (!confirm("This EXECUTES the project's test command twice (branch base and head) on this machine, not isolated. Continue?")) return;
          btn.disabled = true;
          out.innerHTML = `<div class="muted">Running the tests at the base and at the head… this can take minutes.</div>`;
          const d = await api("/api/prove", {
            method: "POST",
            headers: {"Content-Type": "application/json", "X-Devtruth": "1"},
            body: JSON.stringify({branch}),
          });
          const p = d.proof, c = p.counts;
          summaries[branch] = `<div class="sum-out"><b>Proof</b> (not isolated): base ${esc(p.base_sha.slice(0, 8))} had ${p.base.tests} tests / ${p.base.failed} failed; head ${esc(p.head_sha.slice(0, 8))} has ${p.head.tests} tests / ${p.head.failed} failed.\\n`
            + `Fixed (failed before, pass now): ${c.fixed} · Broken (passed before, fail now): ${c.broken} · Still failing: ${c.still_failing} · New passing: ${c.new_passing} · New failing: ${c.new_failing}`
            + (p.notes.length ? "\\n! " + p.notes.map(esc).join("\\n! ") : "") + `</div>`;
        } else if (btn.dataset.act === "package") {
          out.innerHTML = `<div class="muted">Loading the packet…</div>`;
          const d = await api("/api/evidence?branch=" + encodeURIComponent(branch));
          summaries[branch] = `<div class="muted">Evidence packet (${d.chars} characters)</div><div class="sum-out">${esc(d.text)}</div>`;
        } else {
          const model = box.querySelector('[data-role="model"]').value;
          if (!model) { out.innerHTML = `<div class="sum-problems">Choose a model first.</div>`; return; }
          btn.disabled = true;
          out.innerHTML = `<div class="muted">Calling ${esc(model)}… (usually 15-60 s)</div>`;
          const d = await api("/api/summarize", {
            method: "POST",
            headers: {"Content-Type": "application/json", "X-Devtruth": "1"},
            body: JSON.stringify({branch, model}),
          });
          summaries[branch] = renderSummary(d);
        }
        out.innerHTML = summaries[branch];
      } catch (err) {
        out.innerHTML = `<div class="sum-problems">Error: ${esc(err.message)}</div>`;
      } finally {
        btn.disabled = false;
      }
    });

    let allWorkItems = [];
    let activeFilter = "ALL";

    function renderWorkItems() {
      const box = document.getElementById("workItemsBox");
      const list = activeFilter === "ALL" ? allWorkItems : allWorkItems.filter(i => i.state === activeFilter);
      if (!list.length) {
        box.innerHTML = `<div class="muted">No items for the selected filter.</div>`;
        return;
      }
      const stCls = (s) => s === "READY_FOR_REVIEW" ? "ok" : (s === "NEEDS_ATTENTION" ? "fail" : (s === "IN_PROGRESS" ? "warn" : "neutral"));
      const stLabel = (s) => ({NEEDS_ATTENTION: "NEEDS ATTENTION", READY_FOR_REVIEW: "READY FOR REVIEW", IN_PROGRESS: "IN PROGRESS", IDLE: "IDLE", TRANSFERRED: "TRANSFERRED", MERGED: "MERGED", LONG_LIVED: "LONG-LIVED BRANCH"}[s] || s);
      const modelOpts = `<option value="">— choose a model —</option>` + models.map(m =>
        `<option value="${esc(m.name)}"${m.installed ? "" : " disabled"}>${esc(m.name)}${m.installed ? "" : " (not installed)"}</option>`).join("");

      box.innerHTML = list.map(it => {
        const g = it.git;
        const mergeOut = (g.merge_vs_default || {}).outcome || "—";
        const mCls = mergeOut === "NO_CONFLICT" ? "ok" : (mergeOut === "CONFLICT" ? "fail" : "neutral");
        const rep = it.report;
        const cc = it.cross_check;
        const ccBadge = cc ? badge(cc.status, cc.status === "VERIFIED" ? "ok" : (cc.status === "CLAIM_MISMATCH" ? "fail" : "warn")) : badge("NO REPORT", "neutral");
        const vf = it.verify.freshness;
        const vfCls = vf === "FRESH_PASS" ? "ok" : (vf === "STALE" ? "warn" : (vf === "UNVERIFIED" ? "neutral" : "fail"));

        const fileList = (g.files || []).slice(0, 25).map(f => `<li class="mono">${esc(f)}</li>`).join("");
        const moreFiles = g.files_count > 25 ? `<li class="muted">... and ${g.files_count - 25} more files</li>` : "";
        const unrepList = cc && cc.unreported_sample && cc.unreported_sample.length
          ? `<div style="margin-top:4px;color:var(--yellow);font-size:12px;">Not mentioned in the report (${cc.unreported_count}): <span class="mono">${esc(cc.unreported_sample.join(", "))}</span></div>`
          : "";

        return `<article class="work-card state-${esc(it.state)}">
          <div class="work-head">
            <div class="work-title">
              ${it.task_key ? badge(it.task_key, "neutral") + " " : ""}${esc(it.title)}
            </div>
            <div style="display:flex;gap:6px;align-items:center;">
              <span class="muted">${ageFmt(it.age_seconds)} ago</span>
              ${badge(stLabel(it.state), stCls(it.state))}
            </div>
          </div>
          <div class="verdict-bar">${esc(it.developer_summary)}</div>
          <div class="meta-grid">
            <div class="meta-k">Branch / WT</div>
            <div><span class="mono">${esc(it.branch)}</span> @ <span class="mono">${esc(it.head_sha)}</span>${it.worktree_path ? ` · <span class="muted mono">${esc(it.worktree_path)}</span>` : ""}</div>

            ${(it.live_agents || []).length ? `<div class="meta-k">Live agents</div><div>${it.live_agents.map(a => badge(a.agent + " " + a.address + " · " + (a.status === "working" ? "working" : a.status === "idle" ? "waiting" : a.status), a.status === "working" ? "warn" : "neutral")).join(" ")}</div>` : ""}

            ${(it.risk && it.risk.level !== "n/a") ? `<div class="meta-k">Size / risk</div><div>
              <b>${it.risk.files}</b> files in <b>${it.risk.areas}</b> areas
              ${it.risk.level === "high" ? " · " + badge("RISKY", "fail") + ` <span class="muted">${esc(it.risk.reasons.join("; "))}</span>` : ""}
              ${it.risk.rank_text ? ` <span class="muted">(${esc(it.risk.rank_text)})</span>` : ""}
            </div>` : ""}
            ${(it.review_chain && (it.review_chain.steps.length || (it.review_chain.qualified_reviews || []).length)) ? `<div class="meta-k">Reviews</div><div>
              ${badge("implementation" + (it.report && it.report.agent ? ": " + it.report.agent : ""), it.report ? "ok" : "neutral")}
              ${it.review_chain.steps.map(s => " → " + badge(s.reviewer + (s.done ? " ✓" : " ✗"), s.done ? (s.covers_head === false ? "warn" : "ok") : (it.review_chain.required ? "fail" : "neutral"))).join("")}
              ${(it.review_chain.qualified_reviews || []).filter(qr => !it.review_chain.steps.some(s => s.done && (qr.agent || "").toLowerCase() === s.reviewer.toLowerCase())).map(qr => {
                const fd = qr.findings && qr.findings.critical != null ? ` (${qr.findings.critical}C/${qr.findings.important}I/${qr.findings.minor}M)` : "";
                return " → " + badge((qr.agent || qr.path) + " ✓" + fd, qr.covers_head === false ? "warn" : "ok");
              }).join("")}
              ${it.review_chain.required && it.review_chain.missing.length ? ` <span class="muted">missing: ${esc(it.review_chain.missing.join(", "))}</span>` : ""}
            </div>` : ((it.reviews || []).length ? `<div class="meta-k">Reviews</div><div class="muted">${it.reviews.map(r => esc(r.path)).join(", ")}</div>` : "")}
            ${(it.transfer && it.transfer.state && it.transfer.state !== "none") ? (() => {
              const tr = it.transfer;
              const tMap = {transferred: ["transferred", "ok"], likely_transferred: ["likely transferred", "warn"], partial: ["partial transfer", "warn"], pending: ["pending transfer", "neutral"]};
              const [tLbl, tCls] = tMap[tr.state] || [tr.state, "neutral"];
              return `<div class="meta-k">Transfer</div><div>${badge(tLbl, tCls)} <span class="muted">vs <span class="mono">${esc(tr.integration_ref || "—")}</span> (${tr.transferred || 0} transferred, ${tr.likely || 0} likely, ${tr.pending || 0} pending)</span></div>`;
            })() : ""}
            ${it.implementer_check ? `<div class="meta-k">Note</div><div>${badge("IMPLEMENTER_MISMATCH", "warn")} <span class="muted">${esc(it.implementer_check.message)}</span></div>` : ""}

            <div class="meta-k">Task</div>
            <div class="mono">${it.task_file ? esc(it.task_file) : `<span class="muted">no task file found (see task_globs in .devtruth/config.json)</span>`}</div>

            <div class="meta-k">Git, measured</div>
            <div>
              <b>${g.commit_count}</b> commit(s) · <b>${g.files_count}</b> files (<span style="color:var(--green)">+${g.insertions}</span> / <span style="color:var(--red)">-${g.deletions}</span>)
              ${g.dirty_count ? " · " + badge(g.dirty_count + " dirty", "warn") : " · " + badge("clean", "ok")}
              · merge vs ${esc(g.base_ref || "main")}: ${badge(mergeOut, mCls)}
              ${g.files_count ? `<details><summary>Show the files really changed (${g.files_count})</summary><ul class="clean" style="margin-top:6px;">${fileList}${moreFiles}</ul></details>` : ""}
            </div>

            <div class="meta-k">Report</div>
            <div>
              ${rep ? `<span class="mono">${esc(rep.path)}</span> <span class="muted">(${esc([rep.agent, rep.model].filter(Boolean).join(" / ") || "agent")})</span> ` : ""}
              ${ccBadge}
              ${it.pr_draft ? ` · <span class="muted">PR draft: <span class="mono">${esc(it.pr_draft)}</span></span>` : ""}
              ${unrepList}
            </div>

            ${(it.diff_findings_summary && (it.diff_findings_summary.block || it.diff_findings_summary.warn)) ? `<div class="meta-k">Diff rules</div><div>
              ${it.diff_findings_summary.block ? badge(it.diff_findings_summary.block + " block", "fail") + " " : ""}
              ${it.diff_findings_summary.warn ? badge(it.diff_findings_summary.warn + " warn", "warn") : ""}
              <span class="muted">${esc((it.diff_findings || []).slice(0, 3).map(f => f.id + " @ " + f.file).join("; "))}</span>
            </div>` : ""}
            ${(it.commit_findings_summary && (it.commit_findings_summary.block || it.commit_findings_summary.warn)) ? `<div class="meta-k">Commit rules</div><div>
              ${it.commit_findings_summary.block ? badge(it.commit_findings_summary.block + " block", "fail") + " " : ""}
              ${it.commit_findings_summary.warn ? badge(it.commit_findings_summary.warn + " warn", "warn") : ""}
              <span class="muted">${esc((it.commit_findings || []).slice(0, 2).map(f => f.sha + " " + f.rule).join("; "))}</span>
            </div>` : ""}
            ${(it.owned_key_findings && it.owned_key_findings.length) ? `<div class="meta-k">Owned keys</div><div>
              ${badge(it.owned_key_findings.length + " finding(s)", it.owned_key_findings.some(f => f.severity === "block") ? "fail" : "warn")}
              <span class="muted">${esc(it.owned_key_findings.slice(0, 2).map(f => f.id + " @ " + f.file).join("; "))}</span>
            </div>` : ""}

            ${(it.test_evidence && it.test_evidence.sources && it.test_evidence.sources.length) ? (() => {
              const te = it.test_evidence, s = te.sources[0];
              const cls = te.level === "FRESH_PASS" ? "ok" : (te.level === "FRESH_FAIL" ? "fail" : "warn");
              const kf = te.known_failed ?? s.known_failed ?? 0;
              const nf = te.new_failed ?? s.new_failed ?? s.failed ?? 0;
              const ftxt = kf ? `${kf} known, ${nf} new failed` : `${s.failed} failed`;
              return `<div class="meta-k">Test run</div><div>${badge(te.level, cls)} <span class="muted">${s.unknown_total ? "tests" : s.total + " " + esc(s.unit)}, ${esc(ftxt)} · <span class="mono">${esc(s.path)}</span> · ${ageFmt(s.age_seconds)} ago · read from disk, not re-run</span></div>`;
            })() : ""}

            <div class="meta-k">Verification</div>
            <div>${badge(vf, vfCls)} <span class="muted">${esc(it.verify.reason)}</span></div>
          </div>
          <div class="sum-box" data-branch="${esc(it.branch)}">
            <div class="sum-row">
              <select data-role="model">${modelOpts}</select>
              <button class="btn-primary" data-act="summarize">Summary via model</button>
              <button data-act="package">Show evidence packet</button>
              <button data-act="prove" title="Runs the project's test command at the base and at the head of this branch">Prove (runs tests twice)</button>
              <span class="muted">The packet (task + report + facts) goes only to the local program you chose, and only when you click.</span>
            </div>
            <div data-role="out">${summaryHtml(it.branch)}</div>
          </div>
        </article>`;
      }).join("");
    }

    async function loadBrief() {
      try { models = (await api("/api/models")).models || []; } catch (e) { models = []; }
      const res = await fetch("/api/brief");
      const data = await res.json();
      allWorkItems = data.items || [];
      renderWorkItems();
    }

    document.getElementById("workFilters").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-filter]");
      if (!btn) return;
      activeFilter = btn.dataset.filter;
      document.querySelectorAll("#workFilters button").forEach(b => b.classList.toggle("active", b === btn));
      renderWorkItems();
    });

    document.getElementById("refreshBtn").addEventListener("click", () => { loadStatus(); loadBrief(); });
    document.getElementById("auditBtn").addEventListener("click", runAudit);
    document.getElementById("reportSelect").addEventListener("change", (e) => {
      document.getElementById("reportInput").value = e.target.value;
      if (e.target.value) runAudit();
    });
    loadStatus();
    loadBrief();
  </script>
</body>
</html>
"""


def _safe_report_path(repo_path: Path, rel_path: str) -> Path | None:
    """Prevents reading files outside the observed repository (path traversal guard)."""
    repo = repo_path.resolve()
    try:
        candidate = (repo / rel_path).resolve()
        candidate.relative_to(repo)
    except (OSError, ValueError):
        return None
    return candidate


def make_handler(repo_path: Path) -> type[BaseHTTPRequestHandler]:
    resolved_repo = repo_path.resolve()

    class DevTruthHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            # Quiet log so the terminal is not flooded
            return

        def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _host_ok(self) -> bool:
            """Defends against DNS rebinding: the server answers only when Host is loopback (127.0.0.1/localhost)."""
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip("[]").lower()
            return host in ("127.0.0.1", "localhost")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not self._host_ok():
                self._send_json({"ok": False, "error": "Host not allowed."}, status=HTTPStatus.FORBIDDEN)
                return
            # CSRF: a browser cannot send this header from another site without a preflight (which we do not approve).
            if self.headers.get("X-Devtruth") != "1" or self.headers.get("Origin") not in (None, f"http://{self.headers.get('Host')}"):
                self._send_json({"ok": False, "error": "Request rejected (origin check)."}, status=HTTPStatus.FORBIDDEN)
                return
            if parsed.path not in ("/api/summarize", "/api/prove"):
                self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return
            if parsed.path == "/api/prove":
                # Executes the project's test command, so the command comes ONLY from the project config, never from the request.
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                    branch = str(json.loads(self.rfile.read(min(length, 10_000)) or b"{}")["branch"])
                except (ValueError, KeyError, TypeError):
                    self._send_json({"ok": False, "error": "Expected: {branch}."}, status=HTTPStatus.BAD_REQUEST)
                    return
                from devtruth.prove import prove

                try:
                    self._send_json({"ok": True, "proof": prove(resolved_repo, branch)})
                except (ValueError, RuntimeError) as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(min(length, 10_000)) or b"{}")
                branch, model = str(body["branch"]), str(body["model"])
            except (ValueError, KeyError, TypeError):
                self._send_json({"ok": False, "error": "Expected: {branch, model}."}, status=HTTPStatus.BAD_REQUEST)
                return
            from devtruth.summarize import summarize

            try:
                result = summarize(resolved_repo, branch, model)
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                return
            except RuntimeError as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_GATEWAY)
                return
            self._send_json({"ok": True, **result})

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if not self._host_ok():
                self._send_json({"ok": False, "error": "Host not allowed."}, status=HTTPStatus.FORBIDDEN)
                return
            if parsed.path == "/api/models":
                from devtruth.summarize import available_models, is_installed

                self._send_json({"ok": True, "models": [
                    {"name": m.name, "note": m.note, "installed": is_installed(m)}
                    for m in available_models(resolved_repo)
                ]})
                return

            if parsed.path == "/api/evidence":
                from devtruth.evidence import build_evidence

                branch = (urllib.parse.parse_qs(parsed.query).get("branch") or [""])[0]
                try:
                    text = build_evidence(resolved_repo, branch)
                except ValueError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                    return
                self._send_json({"ok": True, "branch": branch, "chars": len(text), "text": text})
                return

            if parsed.path == "/":
                body = HTML_PAGE.encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/status":
                self._send_json(collect_status_payload(resolved_repo))
                return

            if parsed.path == "/api/brief":
                self._send_json(collect_work_items(resolved_repo, limit=12))
                return

            if parsed.path == "/api/check-report":
                qs = urllib.parse.parse_qs(parsed.query)
                rel = (qs.get("path") or [""])[0].strip()
                base = (qs.get("base") or [""])[0].strip() or None
                branch = (qs.get("branch") or [""])[0].strip() or None
                if not rel:
                    self._send_json(
                        {"ok": False, "error": "Missing parameter `path`."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                safe = _safe_report_path(resolved_repo, rel)
                if safe is None:
                    self._send_json(
                        {"ok": False, "error": "The path must be inside the repository."},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                self._send_json(audit_report(resolved_repo, safe, base_ref=base, branch=branch))
                return

            self._send_json({"ok": False, "error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return DevTruthHandler


def serve_ui(repo_path: Path, port: int = 8765, open_browser: bool = True) -> int:
    """Start the local read-only HTTP server on 127.0.0.1."""
    import threading

    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(repo_path))
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"devtruth UI is running at {url} (repo: {repo_path.resolve()}); press Ctrl+C to quit.", flush=True)
    if open_browser:
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down the devtruth UI server.", flush=True)
    finally:
        server.server_close()
    return 0
