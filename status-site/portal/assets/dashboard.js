"use strict";

const byId = id => document.getElementById(id);
const notice = byId("notice");
let preview = null;
let confirmId = null;
let busy = false;

async function json(url, options) {
    const response = await fetch(url, options);
    if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(data.error || String(response.status));
    }
    return response.json();
}

function compute(operation, args) {
    return json("/api/compute", {
        method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({operation, arguments: args})
    });
}

function element(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    return node;
}

async function show() {
    const data = await json("/api/dashboard");
    byId("mode").textContent = data.simulation
        ? (data.writable ? "模拟模式 · 可编辑" : "模拟模式 · 只读")
        : (data.writable ? "自托管 · 已登记设备" : "自托管 · 只读");
    byId("host-count").textContent = `${data.hosts.length} 台`;
    byId("hosts").replaceChildren(...data.hosts.map(host => {
        const row = document.createElement("tr");
        row.append(element("td", host.name), element("td", host.provider), element("td", host.status));
        return row;
    }));
    if (!data.hosts.length) {
        const row = document.createElement("tr");
        const cell = element("td", "暂无主机快照。");
        cell.colSpan = 3;
        row.append(cell);
        byId("hosts").append(row);
    }
    byId("providers").textContent = data.providers.join(" · ");
    byId("preview-form").hidden = !data.simulation || !data.writable;
    byId("pair-section").hidden = data.simulation || data.writable;
    byId("compute-note").textContent = data.simulation
        ? "模拟作业使用临时数据库。"
        : "真实算力操作可通过已授权的工程 API 提交。";
    byId("empty-jobs").hidden = data.applications.length > 0;
    byId("jobs").replaceChildren(...data.applications.map(job => {
        const row = document.createElement("li");
        const released = job.releaseState === "released_at_readback";
        const status = released ? "已回收" : ({succeeded: "已完成", queued: "排队中", running: "运行中",
            failed: "失败", expired: "已过期", cancelled: "已取消"}[job.status] || job.status);
        row.append(element("span", `${(job.planId || job.provider || "").toUpperCase()} · ${status}`));
        if (data.simulation && data.writable && job.status === "succeeded" && !released) {
            const button = element("button", "模拟回收");
            button.className = "ops-button";
            button.addEventListener("click", () => act(button, async () => {
                await compute("release", {requestId: crypto.randomUUID(), launchId: job.id, confirmed: true});
                await show();
                notice.textContent = "模拟回收已完成。";
            }));
            row.append(button);
        }
        return row;
    }));
}

async function act(button, work) {
    if (busy) return;
    busy = true;
    button.disabled = true;
    try { await work(); }
    catch (error) { notice.textContent = `操作未完成（${error.message}）。`; }
    finally { button.disabled = false; busy = false; }
}

byId("preview-form").addEventListener("submit", event => {
    event.preventDefault();
    act(event.submitter, async () => {
        preview = null;
        byId("confirmation").hidden = true;
        const plan = byId("plan").value;
        const result = await compute("preview", {provider: "colab", planId: plan, requestId: crypto.randomUUID()});
        preview = {id: result.job.id, plan};
        confirmId = crypto.randomUUID();
        byId("ready").textContent = `${plan.toUpperCase()} 模拟预检已通过。`;
        byId("confirmation").hidden = false;
    });
});

byId("apply").addEventListener("click", event => act(event.currentTarget, async () => {
    if (!preview) return;
    await compute("apply", {requestId: confirmId, previewId: preview.id, planId: preview.plan, confirmed: true});
    preview = null;
    byId("confirmation").hidden = true;
    await show();
    notice.textContent = "模拟申请已完成。";
}));

byId("pair-form").addEventListener("submit", event => {
    event.preventDefault();
    act(event.submitter, async () => {
        const ticket = byId("ticket");
        const response = await fetch("/claim", {method: "POST", headers: {"Content-Type": "text/plain"}, body: ticket.value});
        ticket.value = "";
        if (!response.ok) throw new Error(String(response.status));
        await show();
        notice.textContent = "设备已登记。";
    });
});

show().catch(error => { notice.textContent = `无法读取管理数据（${error.message}）。`; });
