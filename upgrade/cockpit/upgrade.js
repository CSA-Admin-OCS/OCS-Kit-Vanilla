/* global cockpit */
"use strict";

const RESULT_TEXT = {
    upgraded: ["ok", "Upgraded"],
    nothing_to_do: ["ok", "Nothing new"],
    rehearsal_passed: ["ok", "Rehearsal passed"],
    healed: ["ok", "Checked"],
    skipped: ["warn", "Skipped"],
    stopped: ["warn", "Stopped safely"],
    needs_decision: ["warn", "Needs a decision"],
    rolled_back: ["bad", "Rolled back"],
    failed: ["bad", "Failed"],
};
const JOB_TEXT = {
    deploy: "Upgrade", rehearse: "Rehearsal", redeploy: "Redeploy", auto: "Nightly",
    rollback: "Rollback", "rollback-db": "Rollback + DB restore", heal: "Heal",
};

let HOME = null;
let BIN = null;
let state = null;
let tailProc = null;
let tailRun = null;
let pollTimer = null;
let statusWatch = null;

const $ = (id) => document.getElementById(id);

function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
        if (v === null || v === undefined || v === false) continue;
        if (k === "class") node.className = v;
        else if (k === "text") node.textContent = v;
        else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
        else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) {
        if (c === null || c === undefined || c === false) continue;
        node.append(c instanceof Node ? c : document.createTextNode(String(c)));
    }
    return node;
}

function short(sha) { return sha ? sha.slice(0, 8) : "?"; }

function when(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    if (isNaN(d)) return iso;
    return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function run(args, opts) {
    return cockpit.spawn(args, Object.assign({ err: "message" }, opts || {}));
}

async function loadStatus(fetch) {
    const args = [BIN, "status"];
    if (fetch) args.push("--fetch");
    try {
        const out = await run(args);
        state = JSON.parse(out);
        render();
    } catch (e) {
        showBanner("bad", "Could not read upgrade status: " + (e.message || e));
    }
}

function showBanner(kind, text) {
    const b = $("banner");
    if (!text) { b.hidden = true; return; }
    b.className = "banner banner-" + kind;
    b.textContent = text;
    b.hidden = false;
}

function render() {
    const s = state.status || {};
    const running = state.running;
    const pill = $("pill");
    if (running) {
        pill.className = "pill pill-run";
        pill.textContent = (JOB_TEXT[s.job] || s.job || "Run") + " running: " + (s.phase || "");
    } else if (s.result) {
        const [kind, label] = RESULT_TEXT[s.result] || ["warn", s.result];
        pill.className = "pill pill-" + kind;
        pill.textContent = "Last: " + label + " · " + when(s.finished);
    } else {
        pill.className = "pill pill-idle";
        pill.textContent = "No runs yet";
    }

    const incoming = Object.values(state.apps).some(a => a.incoming_count > 0 || (a.deployed && a.upstream && a.deployed !== a.upstream));
    $("btn-deploy").disabled = running || !incoming;
    $("btn-deploy").title = incoming ? "" : "Both apps already run the newest commit";
    $("btn-rehearse").disabled = running || !incoming;
    $("btn-refresh").disabled = running;
    const last = state.last_deploy;
    $("btn-rollback").disabled = running || !last || !last.apps || !Object.keys(last.apps).length;

    $("auto-toggle").checked = !!state.timer.enabled;
    $("auto-next").textContent = state.timer.enabled && state.timer.next ? "(next: " + state.timer.next.replace(/ [A-Z]{3,4}$/, "") + ")" : "";

    renderApps();
    renderRun(s, running);
    renderHistory();
    const sys = state.system || {};
    $("sysline").textContent = `Disk free ${sys.disk_free_gb} GB · memory available ${sys.mem_available_mb} MB · swap free ${sys.swap_free_mb} of ${sys.swap_total_mb} MB · checked ${when(state.checked_at)}`;

    if (!running && s.result === "needs_decision") showBanner("warn", s.message);
    else if (!running && (s.result === "rolled_back" || s.result === "failed")) showBanner("bad", s.message);
    else showBanner(null);

    schedulePoll(running);
    followLog(s);
}

function dot(ok, label) {
    return el("span", { class: "dot " + (ok ? "dot-ok" : "dot-bad"), title: label }, label);
}

function renderApps() {
    const box = $("apps");
    box.replaceChildren();
    for (const [name, a] of Object.entries(state.apps)) {
        if (a.error) {
            box.append(el("div", { class: "card" }, el("h3", { text: name }), el("p", { class: "bad", text: a.error })));
            continue;
        }
        const n = a.incoming_count;
        const upToDate = a.deployed && a.deployed === a.upstream;
        const head = el("div", { class: "card-head" },
            el("h3", { text: name }),
            el("span", { class: "badge " + (upToDate ? "badge-ok" : "badge-new"),
                         text: upToDate ? "Up to date" : (n ? `${n} new commit${n === 1 ? "" : "s"}` : "Update available") }));
        const meta = el("dl", { class: "meta" },
            el("dt", { text: "Running" }), el("dd", {}, el("code", { text: short(a.deployed) }),
                a.deployed_known ? "" : el("span", { class: "muted", text: " (from git; older image)" })),
            el("dt", { text: "Newest" }), el("dd", {}, el("code", { text: short(a.upstream) })),
            el("dt", { text: "Health" }), el("dd", {}, dot(a.healthy, "server"), " ", dot(a.public_ok, "public URL")));
        const card = el("div", { class: "card" }, head, meta);
        if (a.dirty && a.dirty.length) {
            card.append(el("p", { class: "warn small" }, "Edited by hand on the server: ", a.dirty.join(", ")));
        }
        if (a.incoming && a.incoming.length) {
            const list = el("ul", { class: "commits" });
            for (const c of a.incoming) {
                list.append(el("li", {}, el("code", { text: c.sha }), " ", c.subject,
                    el("span", { class: "muted" }, ` · ${c.author}, ${c.when}`)));
            }
            if (n > a.incoming.length) list.append(el("li", { class: "muted", text: `…and ${n - a.incoming.length} more` }));
            card.append(el("details", {}, el("summary", { text: "What's new" }), list));
        }
        box.append(card);
    }
}

function renderRun(s, running) {
    $("run-title").textContent = running ? `${JOB_TEXT[s.job] || s.job} in progress` :
        (s.run_id ? `Last run: ${JOB_TEXT[s.job] || s.job}, ${when(s.started)}` : "Last run");
    $("run-phase").textContent = running ? `${s.phase || ""}${s.detail ? " · " + s.detail : ""}` : "";
    const res = $("run-result");
    if (!running && s.result) {
        const [kind, label] = RESULT_TEXT[s.result] || ["warn", s.result];
        res.className = "result result-" + kind;
        res.replaceChildren(el("strong", { text: label + ". " }), s.message || "");
        if (s.backup_dir) res.append(el("div", { class: "small muted" }, "Backups: ", el("code", { text: s.backup_dir })));
        for (const w of s.warnings || []) res.append(el("div", { class: "small warn", text: "Warning: " + w }));
        res.hidden = false;
    } else {
        res.hidden = true;
    }
    const list = $("checks");
    list.replaceChildren();
    for (const c of s.checks || []) {
        list.append(el("li", { class: c.ok ? "check-ok" : "check-bad" },
            el("span", { class: "mark", text: c.ok ? "✓" : "✗" }),
            el("span", { class: "check-app", text: c.app }),
            el("span", { text: c.name }),
            c.detail ? el("span", { class: "muted small", text: " · " + c.detail }) : null));
    }
}

function renderHistory() {
    const body = $("history");
    body.replaceChildren();
    for (const h of state.history || []) {
        const [kind, label] = RESULT_TEXT[h.result] || ["warn", h.result || "?"];
        const apps = Object.entries(h.apps || {}).map(([k, v]) => `${k} ${v.from || "?"}→${v.to || "?"}`).join(", ");
        body.append(el("tr", {},
            el("td", { text: when(h.started) }),
            el("td", { text: JOB_TEXT[h.job] || h.job }),
            el("td", {}, el("span", { class: "tag tag-" + kind, text: label })),
            el("td", { class: "small" }, apps ? el("div", { text: apps }) : null, el("div", { class: "muted", text: h.message || "" }))));
    }
    if (!body.children.length) body.append(el("tr", {}, el("td", { colspan: 4, class: "muted", text: "No runs yet." })));
}

function schedulePoll(running) {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(() => loadStatus(false), running ? 4000 : 30000);
}

function followLog(s) {
    if (!s.log || s.run_id === tailRun) return;
    tailRun = s.run_id;
    if (tailProc) { tailProc.close(); tailProc = null; }
    const pre = $("log");
    pre.textContent = "";
    tailProc = cockpit.spawn(["tail", "-n", "400", "-F", s.log], { err: "ignore" });
    tailProc.stream(data => {
        const atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 30;
        pre.textContent += data;
        if (pre.textContent.length > 400000) pre.textContent = pre.textContent.slice(-300000);
        if (atBottom) pre.scrollTop = pre.scrollHeight;
    }).catch(() => {});
}

function ask(title, body, okText, danger) {
    return new Promise(resolve => {
        $("modal-title").textContent = title;
        $("modal-body").replaceChildren(...(Array.isArray(body) ? body : [body]));
        const ok = $("modal-ok");
        ok.textContent = okText;
        ok.className = "btn " + (danger ? "btn-danger" : "btn-primary");
        $("modal").hidden = false;
        const done = (v) => { $("modal").hidden = true; ok.onclick = null; $("modal-cancel").onclick = null; resolve(v); };
        ok.onclick = () => done(true);
        $("modal-cancel").onclick = () => done(false);
    });
}

async function startJob(job) {
    try {
        await run(["systemctl", "--user", "start", "--no-block", `ocs-upgrade@${job}.service`]);
        showBanner("ok", `${JOB_TEXT[job] || job} started. It keeps running if you close this page.`);
        tailRun = null;
        setTimeout(() => loadStatus(false), 1500);
    } catch (e) {
        showBanner("bad", "Could not start the job: " + (e.message || e));
    }
}

function changesSummary() {
    return Object.entries(state.apps)
        .filter(([, a]) => a.deployed !== a.upstream)
        .map(([n, a]) => el("li", {}, `${n}: `, el("code", { text: short(a.deployed) }), " → ",
            el("code", { text: short(a.upstream) }), a.incoming_count ? ` (${a.incoming_count} commits)` : ""));
}

async function onDeploy() {
    const ok = await ask("Upgrade production?", [
        el("ul", {}, changesSummary()),
        el("p", { text: "What happens: both databases are backed up, the new code is built and rehearsed on a copy of the data, " +
            "then each app is swapped while a temporary container keeps the site up. " +
            "If any check fails, the app is rolled back and its database restored from the backup taken just before the switch." }),
        el("p", { class: "muted", text: "Takes about 15–30 minutes. You can close this page." }),
    ], "Upgrade now");
    if (ok) startJob("deploy");
}

async function onRehearse() {
    const ok = await ask("Rehearse the upgrade?", [
        el("ul", {}, changesSummary()),
        el("p", { text: "Builds the new code and boots it against a copy of today's data with no internet access, running every check. " +
            "Production is not touched." }),
    ], "Rehearse");
    if (ok) startJob("rehearse");
}

async function onRollback() {
    const last = state.last_deploy;
    const box = el("input", { type: "checkbox", id: "restore-db" });
    const ok = await ask("Roll back the last upgrade?", [
        el("p", {}, `Puts back the containers from before the upgrade of ${when(last.at)} (`,
            Object.entries(last.apps).map(([n, a]) => `${n} → ${short(a.prev_head)}`).join(", "), ").",
            " The site stays up while they are swapped."),
        el("label", { class: "check-line" }, box,
            " Also restore the databases from the backup taken just before that upgrade"),
        el("p", { class: "warn small", text: "Restoring the databases throws away every change made since that upgrade " +
            "(new users, messages, grades, …). Leave it unticked unless the data itself was damaged." }),
    ], "Roll back", true);
    if (ok) startJob(box.checked ? "rollback-db" : "rollback");
}

async function onToggleAuto(ev) {
    const on = ev.target.checked;
    try {
        await run(["systemctl", "--user", on ? "enable" : "disable", "--now", "ocs-upgrade-auto.timer"]);
    } catch (e) {
        showBanner("bad", "Could not change the nightly upgrade: " + (e.message || e));
    }
    loadStatus(false);
}

async function init() {
    const user = await cockpit.user();
    HOME = user.home;
    BIN = HOME + "/ocs-upgrade/bin/ocs-upgrade";
    $("btn-deploy").addEventListener("click", onDeploy);
    $("btn-rehearse").addEventListener("click", onRehearse);
    $("btn-rollback").addEventListener("click", onRollback);
    $("btn-refresh").addEventListener("click", async () => {
        $("btn-refresh").disabled = true;
        $("btn-refresh").textContent = "Checking…";
        await loadStatus(true);
        $("btn-refresh").textContent = "Check for updates";
    });
    $("auto-toggle").addEventListener("change", onToggleAuto);
    statusWatch = cockpit.file(HOME + "/ocs-upgrade/state/status.json", { syntax: JSON });
    statusWatch.watch(() => { if (state) loadStatus(false); }, { read: false });
    await loadStatus(true);
}

document.addEventListener("DOMContentLoaded", () => init().catch(e => showBanner("bad", String(e.message || e))));
