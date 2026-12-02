(() => {
    "use strict";

    const pc = window.portalCommon;
    const AI_API = "/owner/manage/portal/ai-usage";
    const LEGACY_API = "/owner/manage/portal/subscriptions";
    const BJ_OFFSET_MS = 8 * 3600_000;
    const byId = id => document.getElementById(id);

    const PRODUCT_LABELS = new Map([
        ["codex", "Codex"],
        ["chatgpt_web", "ChatGPT 网页"],
        ["claude_code", "Claude Code"],
        ["claude_web", "Claude 网页"],
        ["gemini_cli", "Gemini CLI"],
        ["gemini_web", "Gemini 网页"],
        ["antigravity", "Antigravity"],
        ["t3_code", "T3 Code"]
    ]);

    const COVERAGE_SHORT = new Map([
        ["all_clients", "全客户端"],
        ["local_bound", "本机归属"],
        ["t3_only", "仅 T3 本机"],
        ["unknown", "覆盖待核"]
    ]);

    const COVERAGE_DETAIL = new Map([
        ["windows_bound_partial", "仅本机已归属记录（不含其他未采集设备）"],
        ["all_clients", "全客户端覆盖"],
        ["local_bound", "仅统计本机可归属到该账号的调用记录"],
        ["t3_only", "仅 T3 本机覆盖（不含其他客户端）"],
        ["unknown", "覆盖范围待核（可能不含其他客户端）"]
    ]);

    const ATTRIBUTION_LABELS = new Map([
        ["codex_account_and_reset_epoch", "按 Codex 账号标记与重置周期归属"],
        ["claude_registered_config_and_native_session", "按 Claude 独立配置目录与原生会话归属"]
    ]);

    const METHOD_LABELS = new Map([
        ["full_window", "全窗口累计折算（已用 USD ÷ 累计占用%）"],
        ["paired_delta", "配对采样增量折算（ΔUSD ÷ Δ占用%）"],
        ["local_window_ratio", "本机同窗比例折算（同窗金额 ÷ 实际采样占用%）"]
    ]);

    const PROVIDER_ORDER = new Map([["gpt", 0], ["claude", 1], ["gemini", 2]]);

    const state = {
        loaded: false,
        writable: false,
        authFailed: false,
        error: "",
        plans: [],
        windows: [],
        cards: [],
        uses: [],
        observed: [],
        observedResetCredits: [],
        weeklyValues: [],
        t3Sources: null,
        ccSwitchUsage: null
    };

    const legacy = {
        loaded: false,
        loading: false,
        writable: false,
        error: "",
        items: [],
        observed: []
    };

    let selectedProvider = "all";
    let selectedSort = "next_reset";
    let showArchived = false;
    let loading = false;
    let submitting = false;
    let lastAccounts = [];
    let highlightAccountId = "";

    // UI state preserved across 1s ticks & data refreshes
    const expandedAccountIds = new Set();
    const selectedWeekIdByAcc = new Map();
    const chartMetricByAcc = new Map();
    const chartRangeByAcc = new Map();
    const selectedPointByWeek = new Map();
    const openDetailsIds = new Set();

    // Form controller states
    const planForm = {mode: "create", id: "", version: 0, endsMode: "date", reqId: "", reqHash: "", conflict: null};
    const winForm = {mode: "create", id: "", version: 0, reqId: "", reqHash: "", conflict: null};
    const cardForm = {mode: "create", id: "", version: 0, expMode: "date", reqId: "", reqHash: "", conflict: null};
    const useForm = {cardId: "", version: 0, reqId: "", reqHash: ""};
    const legForm = {mode: "create", id: "", version: 0, reqId: "", reqHash: "", conflict: null};
    let stateConflict = null;

    const planDlg = pc.bindDialogAccessibility(byId("plan-dialog"), () => {
        planForm.conflict = null;
        byId("plan-conflict").hidden = true;
        setDlgBanner("plan-form-banner", "");
    });
    const winDlg = pc.bindDialogAccessibility(byId("win-dialog"), () => {
        winForm.conflict = null;
        byId("win-conflict").hidden = true;
        setDlgBanner("win-form-banner", "");
    });
    const cardDlg = pc.bindDialogAccessibility(byId("card-dialog"), () => {
        cardForm.conflict = null;
        byId("card-conflict").hidden = true;
        setDlgBanner("card-form-banner", "");
    });
    const useDlg = pc.bindDialogAccessibility(byId("use-dialog"), () => {
        useForm.reqId = "";
        useForm.reqHash = "";
        setDlgBanner("use-form-banner", "");
    });
    const legDlg = pc.bindDialogAccessibility(byId("legacy-dialog"), () => {
        legForm.conflict = null;
        byId("legacy-conflict").hidden = true;
        setDlgBanner("legacy-form-banner", "");
    });
    const scDlg = pc.bindDialogAccessibility(byId("ai-sc-dialog"), () => {
        stateConflict = null;
    });

    /* ======================================================================
       Pure Helpers & Honest Formatting (Unknown NEVER becomes 0!)
       ====================================================================== */

    function nonEmptyStr(val) {
        return typeof val === "string" && val.trim() !== "" ? val.trim() : "";
    }

    function nonEmptyNum(val) {
        if (typeof val === "number") return Number.isFinite(val) ? val : null;
        if (typeof val !== "string" || val.trim() === "") return null;
        const n = Number(val);
        return Number.isFinite(n) ? n : null;
    }

    function setBanner(text, tone = "info") {
        const el = byId("sub-banner");
        el.textContent = text;
        el.dataset.tone = tone;
        el.hidden = !text;
    }

    function setDlgBanner(id, text, tone = "bad") {
        const el = byId(id);
        el.textContent = text;
        el.dataset.tone = tone;
        el.hidden = !text;
    }

    function setFieldErr(id, msg) {
        const err = byId(id + "-err");
        const input = byId(id);
        if (input) {
            if (msg) input.setAttribute("aria-invalid", "true");
            else input.removeAttribute("aria-invalid");
        }
        if (err) {
            err.textContent = msg || "";
            err.hidden = !msg;
        }
    }

    function upsert(list, item) {
        const idx = list.findIndex(row => row.id === item.id);
        if (idx >= 0) list[idx] = item;
        else list.unshift(item);
    }

    function planById(id) {
        return state.plans.find(p => p.id === id) || null;
    }

    function windowById(id) {
        return state.windows.find(w => w.id === id) || null;
    }

    function cardById(id) {
        return state.cards.find(c => c.id === id) || null;
    }

    function providerLabel(id) {
        if (id === "unattributed") return "跨账号汇总";
        const found = pc.PROVIDER_MAP.get(id);
        return found ? found.short : (id || "其他");
    }

    function providerMark(id) {
        const found = pc.PROVIDER_MAP.get(id);
        return found ? found.mark : "?";
    }

    function productLabel(product, provider) {
        if (product && PRODUCT_LABELS.has(product)) return PRODUCT_LABELS.get(product);
        if (product) return product;
        return providerLabel(provider);
    }

    function formatPctNumber(n) {
        if (n === null || !Number.isFinite(n)) return "";
        const rounded = Math.round(n * 10) / 10;
        return (Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1)) + "%";
    }

    function formatUsd(raw, opts = {}) {
        const n = nonEmptyNum(raw);
        if (n === null) return "";
        const prefix = opts.prefix !== undefined ? opts.prefix : "$";
        if (n === 0) return prefix + "0.00";
        if (n >= 1000) {
            return prefix + n.toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
        }
        if (n >= 1) {
            return prefix + n.toFixed(2);
        }
        if (n >= 0.01) {
            return prefix + n.toFixed(2);
        }
        return prefix + n.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
    }

    function formatInt(n) {
        return typeof n === "number" && Number.isFinite(n) ? n.toLocaleString("en-US") : "";
    }

    function bjDateKey(ms) {
        if (!Number.isFinite(ms)) return "";
        return new Date(ms + BJ_OFFSET_MS).toISOString().slice(0, 10);
    }

    function formatBeijingShort(value, nowMs) {
        const ms = typeof value === "number" ? value : pc.parseInstant(value);
        if (!Number.isFinite(ms)) return "";
        const iso = new Date(ms + BJ_OFFSET_MS).toISOString();
        const dateStr = iso.slice(0, 10);
        const hm = iso.slice(11, 16);
        if (Number.isFinite(nowMs)) {
            const today = bjDateKey(nowMs);
            const tomorrow = bjDateKey(nowMs + 86_400_000);
            if (dateStr === today) return `今日 ${hm}`;
            if (dateStr === tomorrow) return `明日 ${hm}`;
            if (dateStr.slice(0, 4) === today.slice(0, 4)) return `${iso.slice(5, 10)} ${hm}`;
        }
        return `${iso.slice(5, 10)} ${hm}`;
    }

    function formatBeijingAxisTick(ms, spanMs) {
        if (!Number.isFinite(ms)) return "";
        const iso = new Date(ms + BJ_OFFSET_MS).toISOString();
        if (spanMs <= 36 * 3600_000) return iso.slice(11, 16);
        if (spanMs <= 10 * 86_400_000) return `${iso.slice(5, 10)} ${iso.slice(11, 13)}h`;
        return iso.slice(5, 10);
    }

    function formatDurationCompact(ms) {
        if (!Number.isFinite(ms) || ms < 0) return "";
        const totalMin = Math.floor(ms / 60_000);
        if (totalMin < 1) return "<1分";
        if (totalMin < 60) return `${totalMin}分`;
        const totalHours = Math.floor(totalMin / 60);
        const min = totalMin % 60;
        if (totalHours < 24) return min > 0 ? `${totalHours}小时${min}分` : `${totalHours}小时`;
        const days = Math.floor(totalHours / 24);
        const hours = totalHours % 24;
        return hours > 0 ? `${days}天${hours}时` : `${days}天`;
    }

    function formatRangeText(fromIso, throughIso) {
        const a = fromIso ? pc.formatBeijingFull(fromIso, false) : "";
        const b = throughIso ? pc.formatBeijingFull(throughIso, false) : "";
        if (a && b) return `${a} ～ ${b} 北京时间`;
        if (a) return `自 ${a} 北京时间起`;
        if (b) return `截至 ${b} 北京时间`;
        return "未提供";
    }

    function formatPricingDate(raw) {
        if (!raw) return "未提供日期";
        if (pc.isValidDateOnly(raw)) return `${raw}（仅日期）`;
        const full = pc.formatBeijingFull(raw, false);
        return full ? `${full} 北京时间` : raw;
    }

    function describeCoverage(row) {
        const labelKey = nonEmptyStr(row.coverageLabel);
        if (labelKey && COVERAGE_DETAIL.has(labelKey)) return COVERAGE_DETAIL.get(labelKey);
        if (labelKey) return labelKey;
        return COVERAGE_DETAIL.get(row.coverage) || COVERAGE_DETAIL.get("unknown");
    }

    function describeAttribution(basis) {
        const key = nonEmptyStr(basis);
        if (!key) return "";
        return ATTRIBUTION_LABELS.get(key) || key;
    }

    function describeMethod(method) {
        return METHOD_LABELS.get(method) || "当前样本或口径不足，暂不估算整周额度";
    }

    function computeUsagePercent(win) {
        const effUsed = nonEmptyNum(win.effectiveUsed);
        const effRem = nonEmptyNum(win.effectiveRemaining);
        const total = nonEmptyNum(win.total);
        if (win.unit === "percent") {
            if (effUsed !== null) return Math.max(0, Math.min(100, effUsed));
            if (effRem !== null) return Math.max(0, Math.min(100, 100 - effRem));
            return null;
        }
        if (total !== null && total > 0) {
            if (effUsed !== null) return Math.max(0, Math.min(100, (effUsed / total) * 100));
            if (effRem !== null) return Math.max(0, Math.min(100, ((total - effRem) / total) * 100));
        }
        return null;
    }

    function computeRemainingPercent(win) {
        const used = computeUsagePercent(win);
        if (used === null) return null;
        const effRem = win.unit === "percent" ? nonEmptyNum(win.effectiveRemaining) : null;
        if (effRem !== null) return Math.max(0, Math.min(100, effRem));
        return Math.max(0, Math.min(100, 100 - used));
    }

    function usageTone(usedPct) {
        if (usedPct === null) return "unknown";
        if (usedPct >= 90) return "bad";
        if (usedPct >= 70) return "warn";
        return "good";
    }

    function computeResetPresentation(win, nowMs) {
        const stateKind = win.resetState || "unknown";
        const effMs = pc.parseInstant(win.effectiveResetAt);
        const reportedMs = pc.parseInstant(win.nextResetAt);

        if ((stateKind === "confirmed" || stateKind === "estimated") && Number.isFinite(effMs)) {
            const shortStamp = formatBeijingShort(effMs, nowMs);
            const fullStamp = pc.formatBeijingFull(effMs, false) + " 北京时间";
            const prefix = stateKind === "estimated" ? "预估 " : "";
            if (!Number.isFinite(nowMs)) {
                return {state: stateKind, countdown: `${prefix}等待校时`, stamp: shortStamp, fullStamp, targetMs: effMs};
            }
            const diff = effMs - nowMs;
            if (diff <= 0) {
                return {state: "needs_review", countdown: "重置点已过 · 待核对", stamp: `原定 ${shortStamp}`, fullStamp, targetMs: NaN};
            }
            return {
                state: stateKind,
                countdown: `${prefix}${formatDurationCompact(diff)}后重置`,
                stamp: shortStamp,
                fullStamp,
                targetMs: effMs
            };
        }
        if (stateKind === "needs_review") {
            const ref = Number.isFinite(reportedMs) ? `上次 ${formatBeijingShort(reportedMs, nowMs)}` : "原重置点已过";
            const fullStamp = Number.isFinite(reportedMs) ? pc.formatBeijingFull(reportedMs, false) + " 北京时间" : "";
            return {state: "needs_review", countdown: "重置点已过 · 待核对", stamp: ref, fullStamp, targetMs: NaN};
        }
        return {state: "unknown", countdown: "重置时刻未登记", stamp: "", fullStamp: "", targetMs: NaN};
    }

    function computeWindowTimeProgress(win, linkedWeekRow, nowMs) {
        if (!Number.isFinite(nowMs)) return null;
        let startMs = NaN;
        let endMs = NaN;
        if (linkedWeekRow && linkedWeekRow.windowStartAt && linkedWeekRow.windowEndAt) {
            startMs = pc.parseInstant(linkedWeekRow.windowStartAt);
            endMs = pc.parseInstant(linkedWeekRow.closedAt || linkedWeekRow.windowEndAt);
        } else {
            const dur = nonEmptyNum(win.durationMinutes) || nonEmptyNum(win.intervalMinutes);
            const effEnd = pc.parseInstant(win.effectiveResetAt);
            if (dur !== null && dur > 0 && Number.isFinite(effEnd)) {
                endMs = effEnd;
                startMs = effEnd - dur * 60_000;
            }
        }
        if (!Number.isFinite(startMs) || !Number.isFinite(endMs) || endMs <= startMs) return null;
        if (nowMs < startMs || nowMs > endMs) return null;
        const pct = ((nowMs - startMs) / (endMs - startMs)) * 100;
        return {pct: Math.max(0, Math.min(100, pct)), startMs, endMs};
    }

    function classifyWindow(win, linkedWeekRow) {
        if (linkedWeekRow && nonEmptyStr(linkedWeekRow.linkedPoolId)) return "subpool";
        const title = (win.title || "").toLowerCase();
        if (/(fable|sonnet|opus|cowork|oauth|额外|extra)/.test(title)) return "subpool";
        const dur = nonEmptyNum(win.durationMinutes) || nonEmptyNum(win.intervalMinutes);
        if (win.sourcePeriod === "session" || (dur !== null && dur <= 1440) || /小时|会话|今日|每日/.test(win.title || "")) {
            return "short";
        }
        if (win.sourcePeriod === "weekly" || dur === 10080 || /7\s*天|周/.test(win.title || "")) {
            return "weekly";
        }
        return "other";
    }

    function formatUsdAxis(n) {
        if (n === null || !Number.isFinite(n)) return "";
        if (n === 0) return "$0";
        if (n >= 1000) {
            return "$" + Math.round(n).toLocaleString("en-US");
        }
        if (n >= 10) {
            return "$" + (Number.isInteger(n) ? String(n) : n.toFixed(0));
        }
        return formatUsd(n);
    }

    function formatUsdCompactRange(lo, hi) {
        if (lo === null || hi === null) return "";
        const fmt = v => v >= 100 ? "$" + Math.round(v).toLocaleString("en-US") : formatUsd(v);
        return `区间 ${fmt(lo)}–${fmt(hi)}`;
    }

    function hasSolUltrafastContext(acc, row) {
        const isCodex = acc.product === "codex" || (row && row.product === "codex");
        if (!isCodex) return false;
        const models = Array.isArray(row?.modelBreakdown) ? row.modelBreakdown : [];
        if (models.some(m => typeof m.model === "string" && /sol/i.test(m.model))) return true;
        return Boolean(acc.plan && /pro/i.test(acc.plan.planName || ""));
    }

    function windowKindBadge(kind) {
        if (kind === "short") return "短窗";
        if (kind === "weekly") return "周窗";
        if (kind === "subpool") return "子池";
        return "窗口";
    }

    function formatWindowTitle(win, kind) {
        const raw = nonEmptyStr(win.title) || "额度窗口";
        const dur = nonEmptyNum(win.durationMinutes) || nonEmptyNum(win.intervalMinutes);
        if (kind === "weekly" && raw === "主额度窗口" && dur === 10080) {
            return "7 天主额度";
        }
        return raw;
    }

    function formatAccountDisplayName(product, provider, alias, allAliasesInProduct) {
        const prodName = productLabel(product, provider);
        const clean = nonEmptyStr(alias);
        if (!clean) return prodName;
        const prefix = product ? `${product}-` : "";
        if (prefix && clean.startsWith(prefix)) {
            const tail = clean.slice(prefix.length);
            if (/^[0-9a-f]{8,}$/i.test(tail)) {
                const short6 = tail.slice(0, 6);
                const collides = allAliasesInProduct.filter(a => a !== clean && a.startsWith(prefix + short6)).length > 0;
                return `${prodName} · #${collides ? tail.slice(0, 10) : short6}`;
            }
            return `${prodName} · ${tail}`;
        }
        return `${prodName} · ${clean}`;
    }

    /* ======================================================================
       Unified Account Model Builder
       ====================================================================== */

    function buildAccountModels(nowMs) {
        const accounts = [];
        const obsMap = new Map();

        const providerWeeks = state.weeklyValues.filter(r => r.rangeKind === "provider_week");
        const activeWeeks = providerWeeks.filter(r => r.active !== false);

        const inferProduct = row => {
            if (nonEmptyStr(row.product)) return row.product;
            if (row.provider === "gpt" && /^codex-/i.test(row.id || "")) return "codex";
            return "";
        };

        const ensureObsAccount = (provider, product, alias) => {
            const safeProd = product || inferProduct({provider});
            const key = `obs:${provider}:${safeProd}:${alias}`;
            let acc = obsMap.get(key);
            if (!acc) {
                acc = {
                    id: key,
                    kind: "observed",
                    provider,
                    product: safeProd,
                    rawAlias: alias,
                    displayName: "",
                    plan: null,
                    archived: false,
                    windows: [],
                    weeklyRows: [],
                    resetCredits: [],
                    manualCards: [],
                    alignmentNote: ""
                };
                obsMap.set(key, acc);
                accounts.push(acc);
            }
            return acc;
        };

        // 1. Register observed accounts from provider_week rows & observedResetCredits first so known aliases exist
        for (const row of providerWeeks) {
            if (!row.accountAlias || row.accountAlias === "unattributed") continue;
            const acc = ensureObsAccount(row.provider, row.product, row.accountAlias);
            acc.weeklyRows.push(row);
        }

        for (const rc of state.observedResetCredits) {
            const alias = nonEmptyStr(rc.accountAlias);
            if (!alias) continue;
            const acc = ensureObsAccount(rc.provider, rc.product, alias);
            acc.resetCredits.push(rc);
        }

        // 2. Attach observed quota windows (strict alias match; safe unique reset-timestamp match for unaliased native Codex)
        for (const win of state.observed) {
            const prod = inferProduct(win);
            let alias = nonEmptyStr(win.accountAlias);
            let alignedNote = "";
            if (!alias && win.provider === "gpt" && prod === "codex" && win.nextResetAt) {
                const winEndMs = pc.parseInstant(win.nextResetAt);
                if (Number.isFinite(winEndMs)) {
                    const candidates = activeWeeks.filter(w =>
                        w.provider === "gpt" && w.product === "codex" && w.accountAlias && w.accountAlias !== "unattributed"
                        && Math.abs(pc.parseInstant(w.windowEndAt) - winEndMs) <= 2000
                    );
                    const uniqueAliases = [...new Set(candidates.map(c => c.accountAlias))];
                    if (uniqueAliases.length === 1) {
                        alias = uniqueAliases[0];
                        alignedNote = "原生 Codex 观测与 T3 周窗按重置时刻精确对齐";
                    }
                }
            }
            const acc = ensureObsAccount(win.provider, prod, alias || `native-${win.source || win.id}`);
            acc.windows.push({win, isObserved: true});
            if (alignedNote && !acc.alignmentNote) acc.alignmentNote = alignedNote;
        }

        // Build collision-free display names for observed accounts
        const aliasesByProduct = new Map();
        for (const acc of accounts) {
            const k = `${acc.provider}:${acc.product}`;
            if (!aliasesByProduct.has(k)) aliasesByProduct.set(k, []);
            aliasesByProduct.get(k).push(acc.rawAlias);
        }
        for (const acc of accounts) {
            const list = aliasesByProduct.get(`${acc.provider}:${acc.product}`) || [];
            const isSynthetic = acc.rawAlias.startsWith("native-");
            acc.displayName = isSynthetic
                ? productLabel(acc.product, acc.provider)
                : formatAccountDisplayName(acc.product, acc.provider, acc.rawAlias, list);
        }

        // 3. Merge manual plans on EXACT (provider + alias) match; unmatched plans stay independent
        const obsByExactKey = new Map();
        for (const acc of accounts) {
            if (acc.rawAlias && !acc.rawAlias.startsWith("native-")) {
                const k = `${acc.provider}\0${acc.rawAlias}`;
                if (!obsByExactKey.has(k)) obsByExactKey.set(k, acc);
            }
        }

        const visiblePlans = state.plans
            .filter(p => showArchived || !p.archived)
            .sort((a, b) => Number(Boolean(a.archived)) - Number(Boolean(b.archived)));

        for (const plan of visiblePlans) {
            const childWins = state.windows
                .filter(w => w.planId === plan.id && (showArchived || !w.archived))
                .map(w => ({win: w, isObserved: false}));
            const linkedCards = state.cards.filter(c => !c.archived && c.planId === plan.id);
            const exactKey = `${plan.provider}\0${plan.alias}`;
            const matchedObs = obsByExactKey.get(exactKey);

            if (matchedObs && !matchedObs.plan && !plan.archived) {
                matchedObs.plan = plan;
                matchedObs.hasMergedPlan = true;
                matchedObs.windows.push(...childWins);
                matchedObs.manualCards.push(...linkedCards);
                continue;
            }

            const usePlanNameAsTitle = Boolean(nonEmptyStr(plan.planName) && /[-_]manual$/i.test(plan.alias));
            accounts.push({
                id: `plan:${plan.id}`,
                kind: "manual",
                provider: plan.provider,
                product: "",
                rawAlias: plan.alias,
                displayName: usePlanNameAsTitle ? plan.planName : plan.alias,
                hideTierDuplicate: usePlanNameAsTitle,
                plan,
                hasMergedPlan: false,
                archived: Boolean(plan.archived),
                windows: childWins,
                weeklyRows: [],
                resetCredits: [],
                manualCards: linkedCards,
                alignmentNote: ""
            });
        }

        // 4. Compute rich derived metrics for each Account
        for (const acc of accounts) {
            // Separate active primary week vs active sub-pools vs historical weeks
            const activeRows = acc.weeklyRows.filter(r => r.active !== false);
            const histRows = acc.weeklyRows
                .filter(r => r.active === false)
                .sort((a, b) => (pc.parseInstant(b.closedAt || b.windowEndAt) || 0) - (pc.parseInstant(a.closedAt || a.windowEndAt) || 0));

            const primaryWeek = activeRows.find(r => !nonEmptyStr(r.linkedPoolId)) || activeRows[0] || null;
            const subpoolWeeks = activeRows.filter(r => r !== primaryWeek);

            acc.primaryWeek = primaryWeek;
            acc.subpoolWeeks = subpoolWeeks;
            acc.historicalWeeks = histRows;
            acc.allCycles = [primaryWeek, ...histRows].filter(Boolean);

            // Match each window to its weekly row (if any) & classify
            const weekByPool = new Map(activeRows.map(r => [r.poolId, r]));
            const enrichedWindows = acc.windows.map(({win, isObserved}) => {
                const matchedWeek = (win.sharedKey && weekByPool.get(win.sharedKey))
                    || (primaryWeek && classifyWindow(win, null) === "weekly" ? primaryWeek : null);
                const kind = classifyWindow(win, matchedWeek);
                const usedPct = computeUsagePercent(win);
                const remPct = computeRemainingPercent(win);
                const reset = computeResetPresentation(win, nowMs);
                const timeProgress = (kind === "weekly" || kind === "subpool")
                    ? computeWindowTimeProgress(win, matchedWeek, nowMs)
                    : null;
                return {win, isObserved, kind, matchedWeek, usedPct, remPct, reset, timeProgress};
            });

            // Sort windows inside card: weekly first, then subpools directly under weekly, then short, then other
            const kindRank = {weekly: 0, subpool: 1, short: 2, other: 3};
            enrichedWindows.sort((a, b) => (kindRank[a.kind] ?? 9) - (kindRank[b.kind] ?? 9));
            acc.enrichedWindows = enrichedWindows;

            // Primary headroom & worst tone
            const weeklyWin = enrichedWindows.find(w => w.kind === "weekly") || null;
            const shortWin = enrichedWindows.find(w => w.kind === "short") || null;
            const fallbackWin = enrichedWindows.find(w => w.remPct !== null) || enrichedWindows[0] || null;

            let primaryRemPct = weeklyWin ? weeklyWin.remPct : (fallbackWin ? fallbackWin.remPct : null);
            let primaryUsedPct = weeklyWin ? weeklyWin.usedPct : (fallbackWin ? fallbackWin.usedPct : null);
            // If no observed window, fall back to primaryWeek.usedPercent
            if (primaryUsedPct === null && primaryWeek && nonEmptyNum(primaryWeek.usedPercent) !== null) {
                primaryUsedPct = Math.max(0, Math.min(100, nonEmptyNum(primaryWeek.usedPercent)));
                primaryRemPct = Math.max(0, Math.min(100, 100 - primaryUsedPct));
            }
            acc.primaryWin = weeklyWin || fallbackWin;
            acc.shortWin = shortWin;
            acc.primaryRemPct = primaryRemPct;
            acc.primaryUsedPct = primaryUsedPct;
            acc.shortRemPct = shortWin ? shortWin.remPct : null;

            // Earliest upcoming reset across active windows
            let earliestMs = Infinity;
            let earliestWinObj = null;
            let hasNeedsReview = false;
            for (const ew of enrichedWindows) {
                if (ew.win.archived) continue;
                if (ew.reset.state === "needs_review") hasNeedsReview = true;
                if (Number.isFinite(ew.reset.targetMs) && ew.reset.targetMs < earliestMs) {
                    earliestMs = ew.reset.targetMs;
                    earliestWinObj = ew;
                }
            }
            acc.earliestResetMs = Number.isFinite(earliestMs) ? earliestMs : NaN;
            acc.earliestResetWin = earliestWinObj;
            acc.hasNeedsReview = hasNeedsReview;

            // Reset card totals attached to this account
            const obsCreditSum = acc.resetCredits.reduce((s, c) => s + Math.max(0, nonEmptyNum(c.quantity) || 0), 0);
            const manCardSum = acc.manualCards.reduce((s, c) => s + Math.max(0, Number(c.remainingCount) || 0), 0);
            acc.resetCardCount = obsCreditSum + manCardSum;
            let earliestExp = "";
            let earliestExpMs = Infinity;
            for (const c of [...acc.resetCredits, ...acc.manualCards]) {
                if (!c.expiresAt) continue;
                const ms = pc.isValidDateOnly(c.expiresAt)
                    ? pc.parseInstant(c.expiresAt + "T23:59:59+08:00")
                    : pc.parseInstant(c.expiresAt);
                if (Number.isFinite(ms) && ms < earliestExpMs) {
                    earliestExpMs = ms;
                    earliestExp = c.expiresAt;
                }
            }
            acc.earliestCardExpiry = earliestExp;

            // Weekly USD metrics (primary pool ONLY — NEVER double counting linkedPoolId subpools!)
            acc.valuedUsdNum = primaryWeek ? nonEmptyNum(primaryWeek.valuedUsd) : null;
            acc.estimateUsdNum = primaryWeek ? nonEmptyNum(primaryWeek.estimateUsd) : null;
            acc.remainingEstUsdNum = primaryWeek ? nonEmptyNum(primaryWeek.remainingEstimateUsd) : null;

            // Tone & freshness
            const anyStale = enrichedWindows.some(w => w.isObserved && w.win.sourceStatus === "stale");
            acc.anyStale = anyStale;
            const criticalUsed = [primaryUsedPct, shortWin ? shortWin.usedPct : null].filter(v => v !== null);
            const maxUsed = criticalUsed.length ? Math.max(...criticalUsed) : null;
            if (maxUsed !== null && maxUsed >= 90) acc.tone = "bad";
            else if ((maxUsed !== null && maxUsed >= 70) || anyStale || hasNeedsReview) acc.tone = "warn";
            else if (maxUsed !== null) acc.tone = "good";
            else acc.tone = "unknown";

            // Latest checkedAt
            let latestCheckMs = -Infinity;
            let latestCheckIso = "";
            for (const ew of enrichedWindows) {
                const ms = pc.parseInstant(ew.win.checkedAt);
                if (Number.isFinite(ms) && ms > latestCheckMs) {
                    latestCheckMs = ms;
                    latestCheckIso = ew.win.checkedAt;
                }
            }
            acc.checkedAt = latestCheckIso;
        }

        return accounts;
    }

    function sortAccounts(accounts) {
        const copy = [...accounts];
        const byProv = (a, b) => (PROVIDER_ORDER.get(a.provider) ?? 9) - (PROVIDER_ORDER.get(b.provider) ?? 9)
            || a.displayName.localeCompare(b.displayName, "zh-CN");

        if (selectedSort === "headroom") {
            return copy.sort((a, b) => {
                const ar = a.primaryRemPct !== null ? a.primaryRemPct : -1;
                const br = b.primaryRemPct !== null ? b.primaryRemPct : -1;
                if (br !== ar) return br - ar;
                const as = a.shortRemPct !== null ? a.shortRemPct : -1;
                const bs = b.shortRemPct !== null ? b.shortRemPct : -1;
                if (bs !== as) return bs - as;
                return byProv(a, b);
            });
        }
        if (selectedSort === "weekly_value") {
            return copy.sort((a, b) => {
                const av = a.estimateUsdNum ?? a.valuedUsdNum ?? -1;
                const bv = b.estimateUsdNum ?? b.valuedUsdNum ?? -1;
                if (bv !== av) return bv - av;
                return byProv(a, b);
            });
        }
        if (selectedSort === "provider") {
            return copy.sort((a, b) => byProv(a, b));
        }
        // Default: next_reset (earliest upcoming reset first -> needs_review -> unknown)
        return copy.sort((a, b) => {
            const aHas = Number.isFinite(a.earliestResetMs);
            const bHas = Number.isFinite(b.earliestResetMs);
            if (aHas && bHas && a.earliestResetMs !== b.earliestResetMs) return a.earliestResetMs - b.earliestResetMs;
            if (aHas !== bHas) return aHas ? -1 : 1;
            if (a.hasNeedsReview !== b.hasNeedsReview) return a.hasNeedsReview ? -1 : 1;
            return byProv(a, b);
        });
    }

    /* ======================================================================
       Pure-SVG Strict-CSP Visualizations (Zero Inline Styles)
       ====================================================================== */

    function createQuotaGaugeSvg(usedPct, opts = {}) {
        const compact = Boolean(opts.compact);
        const W = 480;
        const h = compact ? 12 : 16;
        const barY = compact ? 2 : 3;
        const barH = compact ? 8 : 10;
        const rx = compact ? 3.5 : 4;
        const svg = pc.svgEl("svg", {
            class: "sub-svg-gauge",
            viewBox: `0 0 ${W} ${h}`,
            preserveAspectRatio: "none",
            "aria-hidden": "true"
        });
        if (compact) svg.dataset.compact = "true";

        const track = pc.svgEl("rect", {
            class: "sub-bar-track",
            x: "0", y: String(barY), width: String(W), height: String(barH), rx: String(rx)
        });
        if (usedPct === null) track.dataset.missing = "true";
        else if (opts.stale) track.dataset.stale = "true";
        svg.append(track);

        if (usedPct !== null) {
            const clamped = Math.max(0, Math.min(100, usedPct));
            const fillW = (clamped / 100) * W;
            if (clamped > 0) {
                const fill = pc.svgEl("rect", {
                    class: "sub-bar-fill",
                    x: "0", y: String(barY),
                    width: Math.max(5, fillW).toFixed(2),
                    height: String(barH),
                    rx: String(rx)
                });
                fill.dataset.tone = opts.stale ? "stale" : usageTone(clamped);
                svg.append(fill);
            } else {
                // Real zero: subtle emerald start indicator distinguishes real 0% from dashed unknown
                svg.append(pc.svgEl("rect", {
                    class: "sub-bar-zero-cap",
                    x: "0", y: String(barY), width: "4", height: String(barH), rx: "2"
                }));
            }

            // 25 / 50 / 75% scale reference ticks for cross-row visual comparability
            for (const q of [W * 0.25, W * 0.5, W * 0.75]) {
                svg.append(pc.svgEl("line", {
                    class: "sub-bar-tick",
                    x1: String(q), y1: String(barY + 1),
                    x2: String(q), y2: String(barY + barH - 1),
                    "vector-effect": "non-scaling-stroke"
                }));
            }
        }

        // Weekly cycle time-progress needle (elapsed % of 7-day cycle)
        if (opts.timePct !== null && Number.isFinite(opts.timePct)) {
            const x = Math.max(3, Math.min(W - 3, (opts.timePct / 100) * W));
            svg.append(
                pc.svgEl("line", {
                    class: "sub-pace-needle",
                    x1: x.toFixed(2), y1: "1",
                    x2: x.toFixed(2), y2: String(h - 1),
                    "vector-effect": "non-scaling-stroke"
                }),
                pc.svgEl("polygon", {
                    class: "sub-pace-diamond",
                    points: `${x.toFixed(2)},0 ${(x + 2.4).toFixed(2)},2.4 ${x.toFixed(2)},4.8 ${(x - 2.4).toFixed(2)},2.4`
                })
            );
        }

        return svg;
    }

    function createValueBulletSvg(valuedNum, estNum, loNum, hiNum) {
        const maxVal = Math.max(hiNum || 0, estNum || 0, valuedNum || 0);
        if (maxVal <= 0) return null;
        const W = 480;
        const scaleMax = maxVal * 1.04;
        const toX = v => Math.max(0, Math.min(W, (v / scaleMax) * W));

        const svg = pc.svgEl("svg", {
            class: "sub-svg-valbar",
            viewBox: `0 0 ${W} 12`,
            preserveAspectRatio: "none",
            "aria-hidden": "true"
        });
        svg.append(pc.svgEl("rect", {
            class: "sub-valbar-track",
            x: "0", y: "2", width: String(W), height: "8", rx: "4"
        }));

        if (estNum !== null && estNum > 0) {
            svg.append(pc.svgEl("rect", {
                class: "sub-valbar-est",
                x: "0", y: "2", width: Math.max(4, toX(estNum)).toFixed(2), height: "8", rx: "4"
            }));
        }
        if (loNum !== null && hiNum !== null && hiNum > loNum) {
            const x1 = toX(loNum);
            const x2 = toX(hiNum);
            svg.append(pc.svgEl("rect", {
                class: "sub-valbar-range",
                x: x1.toFixed(2), y: "1", width: Math.max(3, x2 - x1).toFixed(2), height: "10", rx: "2"
            }));
        }
        if (valuedNum !== null && valuedNum > 0) {
            svg.append(pc.svgEl("rect", {
                class: "sub-valbar-real",
                x: "0", y: "2", width: Math.max(5, toX(valuedNum)).toFixed(2), height: "8", rx: "4"
            }));
        }
        if (estNum !== null && estNum > 0) {
            const ex = Math.min(W - 2, Math.max(2, toX(estNum)));
            svg.append(pc.svgEl("line", {
                class: "sub-valbar-mark",
                x1: ex.toFixed(2), y1: "0.5", x2: ex.toFixed(2), y2: "11.5",
                "vector-effect": "non-scaling-stroke"
            }));
        }
        return svg;
    }

    function normalizeSeriesPoints(row) {
        const raw = Array.isArray(row?.points) ? row.points : [];
        const pts = [];
        for (const p of raw) {
            const ms = pc.parseInstant(p.at);
            if (!Number.isFinite(ms)) continue;
            pts.push({
                at: p.at,
                ms,
                pct: nonEmptyNum(p.usedPercent),
                usd: nonEmptyNum(p.valuedUsd),
                unpriced: typeof p.unpricedCount === "number" ? p.unpricedCount : null,
                breakBefore: p.breakBefore === true
            });
        }
        pts.sort((a, b) => a.ms - b.ms);
        return pts;
    }

    function createMiniSparklineSvg(points, metric) {
        const valid = points.filter(p => (metric === "pct" ? p.pct !== null : p.usd !== null));
        if (valid.length < 2) return null;
        const minT = valid[0].ms;
        const maxT = valid[valid.length - 1].ms;
        if (maxT <= minT) return null;
        const maxY = metric === "pct" ? 100 : Math.max(...valid.map(p => p.usd), 0.01);

        const toX = ms => 2 + ((ms - minT) / (maxT - minT)) * 68;
        const toY = v => 18 - (Math.max(0, v) / maxY) * 15;

        const svg = pc.svgEl("svg", {
            class: "sub-spark",
            viewBox: "0 0 72 20",
            "aria-hidden": "true"
        });
        if (metric === "pct") {
            svg.append(pc.svgEl("line", {class: "sub-spark-ref", x1: "2", y1: "18", x2: "70", y2: "3"}));
        }

        let d = "";
        let open = false;
        let lastX = 0;
        let lastY = 0;
        for (const p of points) {
            const val = metric === "pct" ? p.pct : p.usd;
            if (p.breakBefore || val === null) {
                open = false;
                continue;
            }
            const x = toX(p.ms);
            const y = toY(val);
            d += `${open ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)} `;
            open = true;
            lastX = x;
            lastY = y;
        }
        if (d) {
            svg.append(pc.svgEl("path", {class: "sub-spark-line", d: d.trim()}));
            svg.append(pc.svgEl("circle", {class: "sub-spark-dot", cx: lastX.toFixed(1), cy: lastY.toFixed(1), r: "2"}));
        }
        return svg;
    }

    function createPaceCompareSvg(usedPct, timePct) {
        const svg = pc.svgEl("svg", {
            class: "sub-pace-svg",
            viewBox: "0 0 420 58",
            role: "img",
            "aria-label": `周内消耗进度 ${usedPct !== null ? formatPctNumber(usedPct) : "未提供"} 对照周期时间进度 ${timePct !== null ? formatPctNumber(timePct) : "未知"}`
        });

        const labelW = 74;
        const rightW = 54;
        const trackX = labelW;
        const trackW = 420 - labelW - rightW;

        // Vertical 0 / 25 / 50 / 75 / 100% grid hairlines
        for (const q of [0, 0.25, 0.5, 0.75, 1]) {
            const x = trackX + q * trackW;
            svg.append(pc.svgEl("line", {class: "sub-ts-grid", x1: x.toFixed(1), y1: "4", x2: x.toFixed(1), y2: "46"}));
            const t = pc.svgEl("text", {class: "sub-ts-tick-label", x: x.toFixed(1), y: "56", "text-anchor": "middle"});
            t.textContent = `${q * 100}%`;
            svg.append(t);
        }

        const drawRow = (y, label, pct, toneClass, isTime) => {
            const lbl = pc.svgEl("text", {class: "sub-ts-tick-label", x: "0", y: String(y + 9)});
            lbl.textContent = label;
            svg.append(lbl);

            const track = pc.svgEl("rect", {
                class: "sub-bar-track",
                x: String(trackX), y: String(y), width: String(trackW), height: "11", rx: "5.5"
            });
            if (pct === null) track.dataset.missing = "true";
            svg.append(track);

            if (pct !== null) {
                const w = (Math.max(0, Math.min(100, pct)) / 100) * trackW;
                if (w > 0) {
                    const fill = pc.svgEl("rect", {
                        class: "sub-bar-fill",
                        x: String(trackX), y: String(y), width: Math.max(3, w).toFixed(1), height: "11", rx: "5.5"
                    });
                    fill.dataset.tone = isTime ? "navy" : toneClass;
                    svg.append(fill);
                } else if (!isTime) {
                    svg.append(pc.svgEl("rect", {
                        class: "sub-bar-zero-cap",
                        x: String(trackX), y: String(y), width: "3", height: "11", rx: "1.5"
                    }));
                }
            }

            const valText = pc.svgEl("text", {
                class: "sub-ts-tick-label",
                x: String(trackX + trackW + 8), y: String(y + 9)
            });
            valText.textContent = pct !== null ? formatPctNumber(pct) : "未提供";
            svg.append(valText);
        };

        drawRow(6, "额度已用", usedPct, usageTone(usedPct), false);
        drawRow(26, "周期已过", timePct, "navy", true);

        // Connecting pace marker line between the two tracks when both exist
        if (timePct !== null) {
            const tx = trackX + (timePct / 100) * trackW;
            svg.append(pc.svgEl("line", {
                class: "sub-pace-needle",
                x1: tx.toFixed(1), y1: "4", x2: tx.toFixed(1), y2: "39"
            }));
        }

        return svg;
    }

    function createTimeSeriesPanel(row, accId, nowMs) {
        const panel = pc.el("div", "sub-drill-panel");
        const points = normalizeSeriesPoints(row);
        const pctPts = points.filter(p => p.pct !== null);
        const usdPts = points.filter(p => p.usd !== null);
        const hasPctSeries = pctPts.length >= 2;
        const hasUsdSeries = usdPts.length >= 2;

        // Choose default metric intelligently; respect explicit user clicks (including switching to Pace Compare!)
        let metric = chartMetricByAcc.get(accId);
        if (!metric) {
            metric = hasPctSeries ? "pct" : (hasUsdSeries ? "usd" : "pct");
        } else if (metric === "usd" && !hasUsdSeries) {
            metric = "pct";
        }

        const winStartMs = pc.parseInstant(row.windowStartAt);
        const winEndMs = pc.parseInstant(row.windowEndAt);
        const closedMs = pc.parseInstant(row.closedAt);
        const effEndMs = Number.isFinite(closedMs) ? closedMs : winEndMs;
        const hasFullWin = Number.isFinite(winStartMs) && Number.isFinite(effEndMs) && effEndMs > winStartMs;

        // Default range: if observed span is < 30% of full window, default to "observed" so points aren't crushed
        const activePts = metric === "pct" ? pctPts : usdPts;
        let rangeMode = chartRangeByAcc.get(accId);
        if (!rangeMode && activePts.length >= 2 && hasFullWin) {
            const obsSpan = activePts[activePts.length - 1].ms - activePts[0].ms;
            rangeMode = obsSpan < (effEndMs - winStartMs) * 0.3 ? "observed" : "window";
        }
        if (!rangeMode) rangeMode = hasFullWin ? "window" : "observed";

        const head = pc.el("div", "sub-panel-head");
        const hasChart = (metric === "pct" && hasPctSeries) || (metric === "usd" && hasUsdSeries);
        head.append(pc.el("h4", "sub-panel-title", hasChart
            ? (metric === "pct" ? "周内额度消耗趋势" : "周内累计 API 等价趋势")
            : "消耗进度 vs 周期时间进度"));

        const controls = pc.el("div", "sub-chart-controls");
        if (hasPctSeries || hasUsdSeries) {
            const metricSeg = pc.el("div", "sub-mini-seg");
            metricSeg.setAttribute("role", "group");
            metricSeg.setAttribute("aria-label", "图表指标");
            const btnPct = pc.el("button", "", hasPctSeries ? `已用% (${pctPts.length}点)` : "进度对照");
            btnPct.type = "button";
            btnPct.setAttribute("aria-pressed", String(metric === "pct"));
            btnPct.addEventListener("click", () => {
                chartMetricByAcc.set(accId, "pct");
                renderAccounts();
            });
            metricSeg.append(btnPct);

            if (hasUsdSeries) {
                const btnUsd = pc.el("button", "", `累计 USD (${usdPts.length}点)`);
                btnUsd.type = "button";
                btnUsd.setAttribute("aria-pressed", String(metric === "usd"));
                btnUsd.addEventListener("click", () => {
                    chartMetricByAcc.set(accId, "usd");
                    renderAccounts();
                });
                metricSeg.append(btnUsd);
            }
            controls.append(metricSeg);
        }

        if (hasChart && hasFullWin) {
            const rangeSeg = pc.el("div", "sub-mini-seg");
            rangeSeg.setAttribute("role", "group");
            rangeSeg.setAttribute("aria-label", "时间轴范围");
            const bObs = pc.el("button", "", "观测区间");
            bObs.type = "button";
            bObs.setAttribute("aria-pressed", String(rangeMode === "observed"));
            bObs.addEventListener("click", () => {
                chartRangeByAcc.set(accId, "observed");
                renderAccounts();
            });
            const bWin = pc.el("button", "", "整周对照");
            bWin.type = "button";
            bWin.setAttribute("aria-pressed", String(rangeMode === "window"));
            bWin.addEventListener("click", () => {
                chartRangeByAcc.set(accId, "window");
                renderAccounts();
            });
            rangeSeg.append(bObs, bWin);
            controls.append(rangeSeg);
        }
        head.append(controls);
        panel.append(head);

        // Case A: Fewer than 2 real points for chosen metric -> honest Pace vs Usage bullet graphic (NO fake curve!)
        if (!hasChart) {
            const usedPct = nonEmptyNum(row.usedPercent);
            let timePct = null;
            if (hasFullWin && Number.isFinite(nowMs)) {
                if (nowMs >= effEndMs) timePct = 100;
                else if (nowMs > winStartMs) timePct = ((nowMs - winStartMs) / (effEndMs - winStartMs)) * 100;
                else timePct = 0;
            }
            const wrap = pc.el("div", "sub-pace-compare");
            wrap.append(createPaceCompareSvg(usedPct, timePct));
            const capText = pctPts.length === 1
                ? `仅有 1 个真实百分比采样点（${pc.formatBeijingFull(pctPts[0].at, false)} 北京时间 · ${formatPctNumber(pctPts[0].pct)}），不虚构走势曲线。${hasUsdSeries ? "可切换「累计 USD」查看真实多点金额曲线。" : ""}`
                : "当前缺少多点时间采样，按真实额度与周期时间进度对照展示，不虚构走势或分布图。";
            wrap.append(pc.el("p", "sub-pace-caption", capText));
            panel.append(wrap);
            return panel;
        }

        // Case B: Real multi-point Time Series SVG with strict gap-breaking!
        const W = 540;
        const H = 178;
        const padL = 54;
        const padR = 16;
        const padT = 16;
        const padB = 26;
        const plotW = W - padL - padR;
        const plotH = H - padT - padB;

        const firstMs = activePts[0].ms;
        const lastMs = activePts[activePts.length - 1].ms;
        let xMin = rangeMode === "window" && hasFullWin ? winStartMs : firstMs;
        let xMax = rangeMode === "window" && hasFullWin ? effEndMs : lastMs;
        if (xMax <= xMin) {
            xMin -= 60_000;
            xMax += 60_000;
        } else if (rangeMode === "observed") {
            const pad = Math.max(60_000, (xMax - xMin) * 0.04);
            xMin -= pad;
            xMax += pad;
        }
        const xSpan = xMax - xMin;
        const toX = ms => padL + ((ms - xMin) / xSpan) * plotW;

        const estUsd = nonEmptyNum(row.estimateUsd);
        const loUsd = nonEmptyNum(row.estimateLowerUsd);
        const hiUsd = nonEmptyNum(row.estimateUpperUsd);
        const maxPointY = metric === "pct" ? 100 : Math.max(...activePts.map(p => p.usd), 0.01);
        const showEstRef = metric === "usd" && estUsd !== null && estUsd > 0 && estUsd <= maxPointY * 2.6;

        let yMax = 100;
        if (metric === "usd") {
            const rawTop = showEstRef ? Math.max(maxPointY, hiUsd || estUsd) * 1.08 : maxPointY * 1.12;
            const mag = Math.pow(10, Math.floor(Math.log10(Math.max(rawTop, 0.001))));
            const step = rawTop / mag <= 2 ? mag * 0.5 : rawTop / mag <= 5 ? mag : mag * 2;
            yMax = Math.ceil(rawTop / step) * step;
        }
        const toY = val => padT + plotH - (Math.max(0, Math.min(yMax, val)) / yMax) * plotH;

        // Selected point readout (static bar, keyboard & click navigable)
        const weekKey = `${accId}:${row.id}:${metric}`;
        let selIdx = selectedPointByWeek.has(weekKey) ? selectedPointByWeek.get(weekKey) : (activePts.length - 1);
        if (selIdx < 0 || selIdx >= activePts.length) selIdx = activePts.length - 1;

        const readout = pc.el("div", "sub-chart-readout");
        const updateReadout = idx => {
            const pt = activePts[idx];
            if (!pt) return;
            const left = pc.el("span", "");
            left.append(
                pc.el("strong", "", pc.formatBeijingFull(pt.at, false) + " 北京时间"),
                document.createTextNode(` · 点 ${idx + 1}/${activePts.length}`)
            );
            const parts = [];
            if (pt.pct !== null) parts.push(`已用 ${formatPctNumber(pt.pct)}`);
            if (pt.usd !== null) parts.push(`累计 ${formatUsd(pt.usd)} USD`);
            if (pt.unpriced !== null && pt.unpriced > 0) parts.push(`${pt.unpriced} 条未计价`);
            if (pt.breakBefore) parts.push("此前存在缺测/重置断点");
            const right = pc.el("strong", "", parts.join(" · ") || "无读数");
            readout.replaceChildren(left, right);
        };
        updateReadout(selIdx);
        panel.append(readout);

        const svg = pc.svgEl("svg", {
            class: "sub-ts-svg",
            viewBox: `0 0 ${W} ${H}`,
            role: "img",
            "aria-label": `${metric === "pct" ? "周内已用百分比" : "周内累计 API 等价 USD"} 时间序列图，共 ${activePts.length} 个真实采样点`
        });

        // Horizontal gridlines & Y ticks
        const yTicks = metric === "pct" ? [0, 25, 50, 75, 100] : [0, yMax * 0.25, yMax * 0.5, yMax * 0.75, yMax];
        for (const tv of yTicks) {
            const y = toY(tv);
            svg.append(pc.svgEl("line", {
                class: tv === 0 ? "sub-ts-axis" : "sub-ts-grid",
                x1: String(padL), y1: y.toFixed(1), x2: String(W - padR), y2: y.toFixed(1)
            }));
            const lbl = pc.svgEl("text", {
                class: "sub-ts-tick-label",
                x: String(padL - 6), y: (y + 3.5).toFixed(1), "text-anchor": "end"
            });
            lbl.textContent = metric === "pct" ? `${tv}%` : formatUsdAxis(tv);
            svg.append(lbl);
        }

        // X axis ticks (4 evenly spaced timestamps in Beijing time)
        for (let i = 0; i <= 3; i++) {
            const t = xMin + (xSpan * i) / 3;
            const x = toX(t);
            const anchor = i === 0 ? "start" : i === 3 ? "end" : "middle";
            const lbl = pc.svgEl("text", {
                class: "sub-ts-tick-label",
                x: x.toFixed(1), y: String(H - 7), "text-anchor": anchor
            });
            lbl.textContent = formatBeijingAxisTick(t, xSpan);
            svg.append(lbl);
        }

        // Reference overlays
        if (metric === "pct" && Number.isFinite(winStartMs) && Number.isFinite(winEndMs) && winEndMs > winStartMs) {
            // Linear time pace line from (winStartMs, 0%) to (winEndMs, 100%), clipped to [xMin, xMax]
            const t1 = Math.max(xMin, winStartMs);
            const t2 = Math.min(xMax, winEndMs);
            if (t2 > t1) {
                const p1 = ((t1 - winStartMs) / (winEndMs - winStartMs)) * 100;
                const p2 = ((t2 - winStartMs) / (winEndMs - winStartMs)) * 100;
                svg.append(pc.svgEl("line", {
                    class: "sub-ts-pace",
                    x1: toX(t1).toFixed(1), y1: toY(p1).toFixed(1),
                    x2: toX(t2).toFixed(1), y2: toY(p2).toFixed(1)
                }));
            }
        }
        if (showEstRef) {
            if (loUsd !== null && hiUsd !== null && hiUsd > loUsd) {
                const yHi = toY(hiUsd);
                const yLo = toY(loUsd);
                svg.append(pc.svgEl("rect", {
                    class: "sub-ts-ref-band",
                    x: String(padL), y: yHi.toFixed(1), width: String(plotW), height: Math.max(1, yLo - yHi).toFixed(1)
                }));
            }
            const yEst = toY(estUsd);
            svg.append(pc.svgEl("line", {
                class: "sub-ts-ref-line",
                x1: String(padL), y1: yEst.toFixed(1), x2: String(W - padR), y2: yEst.toFixed(1)
            }));
        }
        if (Number.isFinite(nowMs) && nowMs >= xMin && nowMs <= xMax && row.active !== false) {
            const nx = toX(nowMs);
            svg.append(pc.svgEl("line", {
                class: "sub-ts-now-line",
                x1: nx.toFixed(1), y1: String(padT), x2: nx.toFixed(1), y2: String(padT + plotH)
            }));
        }
        if (Number.isFinite(closedMs) && closedMs >= xMin && closedMs <= xMax) {
            const cx = toX(closedMs);
            svg.append(pc.svgEl("line", {
                class: "sub-ts-closed-line",
                x1: cx.toFixed(1), y1: String(padT), x2: cx.toFixed(1), y2: String(padT + plotH)
            }));
        }

        // Build gap-breaking segments across ALL chronological points (missing metric OR breakBefore splits the line!)
        const segments = [];
        let curSeg = [];
        let gapCount = 0;
        for (const p of points) {
            const val = metric === "pct" ? p.pct : p.usd;
            if (p.breakBefore) {
                if (curSeg.length) {
                    segments.push(curSeg);
                    curSeg = [];
                }
                gapCount += 1;
                if (p.ms >= xMin && p.ms <= xMax) {
                    const gx = toX(p.ms);
                    svg.append(pc.svgEl("line", {
                        class: "sub-ts-gap-mark",
                        x1: gx.toFixed(1), y1: String(padT), x2: gx.toFixed(1), y2: String(padT + plotH)
                    }));
                }
            }
            if (val === null) {
                if (curSeg.length) {
                    segments.push(curSeg);
                    curSeg = [];
                    gapCount += 1;
                }
                continue;
            }
            curSeg.push({p, val, x: toX(p.ms), y: toY(val)});
        }
        if (curSeg.length) segments.push(curSeg);

        // Render area fills & polylines strictly within continuous segments (NEVER bridge gaps!)
        const baseY = toY(0).toFixed(1);
        for (const seg of segments) {
            if (seg.length < 2) continue;
            const lineD = seg.map((pt, i) => `${i === 0 ? "M" : "L"}${pt.x.toFixed(1)},${pt.y.toFixed(1)}`).join(" ");
            const areaD = `${lineD} L${seg[seg.length - 1].x.toFixed(1)},${baseY} L${seg[0].x.toFixed(1)},${baseY} Z`;
            const areaEl = pc.svgEl("path", {class: "sub-ts-area", d: areaD});
            areaEl.dataset.metric = metric;
            const lineEl = pc.svgEl("path", {class: "sub-ts-line", d: lineD});
            lineEl.dataset.metric = metric;
            svg.append(areaEl, lineEl);
        }

        // Render interactive focusable point dots
        const dotNodes = [];
        const selectPoint = idx => {
            selIdx = idx;
            selectedPointByWeek.set(weekKey, idx);
            for (let j = 0; j < dotNodes.length; j++) {
                dotNodes[j].dataset.selected = String(j === idx);
                dotNodes[j].setAttribute("r", j === idx ? "4.6" : "3");
            }
            updateReadout(idx);
        };

        activePts.forEach((pt, idx) => {
            const val = metric === "pct" ? pt.pct : pt.usd;
            const cx = toX(pt.ms);
            const cy = toY(val);
            const dot = pc.svgEl("circle", {
                class: "sub-ts-point",
                cx: cx.toFixed(1),
                cy: cy.toFixed(1),
                r: idx === selIdx ? "4.6" : "3"
            });
            dot.dataset.metric = metric;
            dot.dataset.selected = String(idx === selIdx);
            if (pt.unpriced !== null && pt.unpriced > 0) dot.dataset.partial = "true";
            dotNodes.push(dot);

            const hit = pc.svgEl("circle", {
                class: "sub-ts-hit",
                cx: cx.toFixed(1),
                cy: cy.toFixed(1),
                r: "10",
                tabindex: "0",
                role: "button",
                "aria-label": `${pc.formatBeijingFull(pt.at, false)} 北京时间，${metric === "pct" ? `已用 ${formatPctNumber(val)}` : `累计 ${formatUsd(val)} USD`}`
            });
            hit.addEventListener("click", () => selectPoint(idx));
            hit.addEventListener("focus", () => selectPoint(idx));
            hit.addEventListener("keydown", e => {
                if (e.key === "ArrowLeft" && idx > 0) {
                    e.preventDefault();
                    selectPoint(idx - 1);
                } else if (e.key === "ArrowRight" && idx < activePts.length - 1) {
                    e.preventDefault();
                    selectPoint(idx + 1);
                } else if (e.key === "Enter" || e.key === " ") {
                    e.preventDefault();
                    selectPoint(idx);
                }
            });
            svg.append(dot, hit);
        });

        panel.append(svg);

        // Concise chart legend
        const legend = pc.el("div", "sub-ts-legend");
        const addLeg = (kind, text) => {
            const item = pc.el("span", "sub-leg-item");
            const sw = pc.el("span", "sub-leg-swatch");
            if (kind) sw.dataset.kind = kind;
            item.append(sw, document.createTextNode(text));
            legend.append(item);
        };
        addLeg(metric === "usd" ? "usd" : "", metric === "pct" ? "真实采样已用%" : "真实累计 API 等价 USD");
        if (metric === "pct" && hasFullWin) addLeg("pace", "均匀时间进度基准");
        if (showEstRef) addLeg("est", `整周估算 ${formatUsd(estUsd)}`);
        if (gapCount > 0) addLeg("gap", "缺测/断点已断线");
        if (Number.isFinite(closedMs)) addLeg("gap", `提前结束 ${formatBeijingShort(closedMs, nowMs)}`);
        panel.append(legend);

        return panel;
    }

    function createModelAndBasisPanel(row, acc) {
        const panel = pc.el("div", "sub-drill-panel");

        // 1. Model Mix Breakdown (GitHub Billing Usage style)
        const mixHead = pc.el("div", "sub-panel-head");
        mixHead.append(pc.el("h4", "sub-panel-title", "模型混合与窗口明细"));
        const rawModels = Array.isArray(row?.modelBreakdown) ? row.modelBreakdown : [];
        if (rawModels.length) {
            mixHead.append(pc.el("span", "p-chip", `${rawModels.length} 个模型`));
        }
        panel.append(mixHead);

        if (rawModels.length) {
            const sorted = [...rawModels].sort((a, b) => (nonEmptyNum(b.valuedUsd) ?? -1) - (nonEmptyNum(a.valuedUsd) ?? -1));
            const sumUsd = sorted.reduce((s, m) => s + (nonEmptyNum(m.valuedUsd) || 0), 0);

            if (sumUsd > 0) {
                const barSvg = pc.svgEl("svg", {
                    class: "sub-mix-svg",
                    viewBox: "0 0 360 10",
                    preserveAspectRatio: "none",
                    "aria-hidden": "true"
                });
                let cursorX = 0;
                sorted.forEach((m, idx) => {
                    const v = nonEmptyNum(m.valuedUsd);
                    if (v === null || v <= 0) return;
                    const w = (v / sumUsd) * 360;
                    barSvg.append(pc.svgEl("rect", {
                        class: `sub-mix-seg-${idx % 6}`,
                        x: cursorX.toFixed(2), y: "0", width: Math.max(1.5, w).toFixed(2), height: "10"
                    }));
                    cursorX += w;
                });
                panel.append(barSvg);
            }

            const list = pc.el("div", "sub-mix-list");
            sorted.forEach((m, idx) => {
                const mRow = pc.el("div", "sub-mix-row");
                const dot = pc.el("span", "sub-mix-dot");
                dot.dataset.idx = String(idx % 6);

                const nameWrap = pc.el("div", "");
                nameWrap.append(pc.el("span", "sub-mix-name", m.model));
                const subParts = [];
                if (typeof m.requests === "number") subParts.push(`${formatInt(m.requests)} 次`);
                if (typeof m.unpricedCount === "number" && m.unpricedCount > 0) subParts.push(`${m.unpricedCount} 未计价`);
                if (subParts.length) nameWrap.append(pc.el("span", "sub-mix-sub", subParts.join(" · ")));

                const amtWrap = pc.el("div", "sub-mix-amt");
                const v = nonEmptyNum(m.valuedUsd);
                amtWrap.append(document.createTextNode(v !== null ? formatUsd(v) : "未计价"));
                if (v !== null && sumUsd > 0) {
                    const share = (v / sumUsd) * 100;
                    amtWrap.append(pc.el("span", "sub-mix-pct", `${share < 0.1 && share > 0 ? "<0.1" : share.toFixed(1)}%`));
                }
                if (v !== null) amtWrap.title = `USD ${m.valuedUsd}`;
                mRow.append(dot, nameWrap, amtWrap);
                list.append(mRow);
            });
            panel.append(list);
        } else {
            panel.append(pc.el("p", "sub-pace-caption", "该周期暂无分模型计价明细。"));
        }

        // 2. Estimation Caveat (strictly truthful for local_estimate & rounding bounds!)
        if (row) {
            if (row.reasonCode === "local_estimate") {
                const lo = formatUsd(row.estimateLowerUsd);
                const hi = formatUsd(row.estimateUpperUsd);
                const rangeNote = lo && hi ? `估算区间 ${lo}～${hi} 仅反映百分比舍入误差，不含其他未采集客户端。` : "估算仅基于本机已归属记录，不含其他未采集客户端。";
                panel.append(pc.el("p", "sub-caveat-note", `账号映射估算：${rangeNote}`));
            } else if (nonEmptyStr(row.reason) && !nonEmptyStr(row.estimateUsd)) {
                const note = pc.el("p", "sub-caveat-note", row.reason);
                note.dataset.tone = "warn";
                panel.append(note);
            }
        }

        // 2b. Codex 6.2 Sol Ultrafast dual-multiplier official reference note
        if (hasSolUltrafastContext(acc, row)) {
            const ufBox = pc.el("div", "sub-caveat-note");
            ufBox.dataset.tone = "warn";
            ufBox.append(pc.el("span", "",
                "6.2 Sol Ultrafast 倍率说明：API 等价截至美西 2027-02-28 按标准×3（2027-03-01 起×6）；符合资格的 Pro 套餐内含额度一直按同模型标准×6 消耗。页面百分比均为原生实测，绝不再乘 6。"
            ));
            const links = pc.el("div", "sub-ext-links");
            const a1 = pc.el("a", "p-ext-link", "OpenAI API 定价 ↗");
            a1.href = "https://developers.openai.com/api/docs/pricing?latest-pricing=ultrafast";
            a1.target = "_blank";
            a1.rel = "noopener noreferrer";
            const a2 = pc.el("a", "p-ext-link", "ChatGPT Pro / Codex 额度说明 ↗");
            a2.href = "https://help.openai.com/en/articles/20001275-chatgpt-work-and-codex";
            a2.target = "_blank";
            a2.rel = "noopener noreferrer";
            links.append(a1, a2);
            ufBox.append(links);
            panel.append(ufBox);
        }

        // 3. Complete Provenance & Attribution Audit Trail
        const dl = pc.el("dl", "sub-audit-dl");
        const rows = [];
        if (acc.plan) {
            if (acc.plan.planName) rows.push(["已登记套餐", `${acc.plan.planName}（档位仅作标识，不作价格或额度倍率换算）`]);
            if (acc.plan.endsAt) {
                const exp = pc.describeExpiry(acc.plan.endsAt, "套餐结束");
                if (exp) rows.push(["套餐结束", exp.text]);
            }
            if (acc.plan.notes) rows.push(["套餐核实备注", acc.plan.notes]);
        }
        if (row) {
            if (row.windowStartAt || row.windowEndAt) {
                rows.push(["周窗口起止", formatRangeText(row.windowStartAt, row.windowEndAt)]);
            }
            if (row.closedAt) {
                rows.push(["实际提前结束", `${pc.formatBeijingFull(row.closedAt, false)} 北京时间（重置提前终结）`]);
            }
            if (row.valuedFromAt || row.valuedThroughAt) {
                rows.push(["已计价区间", formatRangeText(row.valuedFromAt, row.valuedThroughAt)]);
            }
            rows.push(["覆盖范围", describeCoverage(row)]);
            const attr = describeAttribution(row.attributionBasis);
            if (attr) rows.push(["账号归属依据", attr]);
            if (typeof row.coveredRequests === "number") {
                const reqParts = [`已归属 ${formatInt(row.coveredRequests)} 条`];
                if (typeof row.unassignedRequests === "number" && row.unassignedRequests > 0) {
                    reqParts.push(`未分配 ${formatInt(row.unassignedRequests)} 条`);
                }
                if (typeof row.unpricedCount === "number" && row.unpricedCount > 0) {
                    reqParts.push(`未计价 ${formatInt(row.unpricedCount)} 条`);
                }
                rows.push(["请求覆盖", reqParts.join(" · ")]);
            }
            if (typeof row.ccMatchedRequests === "number") {
                rows.push(["CC Switch 重合核对", `${formatInt(row.ccMatchedRequests)} 条成功请求重合（仅交叉验证，不叠加金额）`]);
            }
            rows.push(["费率依据", nonEmptyStr(row.pricingSource) ? `${row.pricingSource}（${formatPricingDate(row.pricingAsOf)}）` : "未提供费率依据"]);
            rows.push(["估值方法", describeMethod(row.estimateMethod)]);
            if (row.estimateDeltaUsd && row.estimateDeltaPercent) {
                const deltaRange = row.estimateFromAt || row.estimateThroughAt
                    ? `（${formatRangeText(row.estimateFromAt, row.estimateThroughAt)}）`
                    : "";
                rows.push(["折算依据", `Δ${formatUsd(row.estimateDeltaUsd)} ÷ Δ${row.estimateDeltaPercent}%${deltaRange}`]);
            }
            if (row.estimateLowerUsd && row.estimateUpperUsd) {
                rows.push(["舍入误差界限", `${formatUsd(row.estimateLowerUsd)} ～ ${formatUsd(row.estimateUpperUsd)} USD（不含遗漏客户端）`]);
            }
            if (row.poolId && row.poolId !== "unattributed") {
                rows.push(["配额池标识", `${row.accountAlias || acc.rawAlias} / ${row.poolId}`]);
            }
        }
        if (acc.alignmentNote) {
            rows.push(["观测对齐说明", acc.alignmentNote]);
        }
        if (acc.checkedAt) {
            rows.push(["最近核对", `${pc.formatBeijingFull(acc.checkedAt, false)} 北京时间`]);
        }
        if (rows.length) {
            dl.replaceChildren(...rows.flatMap(([k, v]) => [pc.el("dt", "", k), pc.el("dd", "", v)]));
            panel.append(dl);
        }

        return panel;
    }

    /* ======================================================================
       Executive Pulse Strip & Live 1-Second Ticker
       ====================================================================== */

    function renderPulseStrip(accounts, nowMs) {
        if (!state.loaded) {
            byId("pulse-best-val").textContent = "—";
            byId("pulse-best-sub").textContent = "读取中";
            byId("pulse-reset-val").textContent = "—";
            byId("pulse-reset-sub").textContent = "对齐服务器北京时间";
            byId("pulse-cards-val").textContent = "—";
            byId("pulse-cards-sub").textContent = "区分观测与手工";
            byId("pulse-weekly-val").textContent = "—";
            byId("pulse-weekly-sub").textContent = "读取中";
            return;
        }

        const activeAccs = accounts.filter(a => !a.archived);

        // 1. Most headroom account
        const rankedByHeadroom = activeAccs
            .filter(a => a.primaryRemPct !== null)
            .sort((a, b) => (b.primaryRemPct - a.primaryRemPct) || ((b.shortRemPct ?? -1) - (a.shortRemPct ?? -1)));
        const bestBtn = byId("pulse-best-btn");
        const bestVal = byId("pulse-best-val");
        const bestSub = byId("pulse-best-sub");
        if (rankedByHeadroom.length) {
            const top = rankedByHeadroom[0];
            bestVal.textContent = `剩 ${formatPctNumber(top.primaryRemPct)}`;
            bestVal.dataset.tone = usageTone(100 - top.primaryRemPct);
            const shortPart = top.shortRemPct !== null ? ` · 短窗 ${formatPctNumber(top.shortRemPct)}` : "";
            bestSub.textContent = `${top.displayName}${shortPart}`;
            bestBtn.dataset.targetAcc = top.id;
            bestBtn.disabled = false;
        } else {
            bestVal.textContent = activeAccs.length ? "暂无读数" : "暂未登记";
            bestVal.dataset.tone = "unknown";
            bestSub.textContent = activeAccs.length ? "未获取到百分比剩余额度" : "可点击上方登记套餐";
            bestBtn.dataset.targetAcc = "";
            bestBtn.disabled = true;
        }

        // 2. Earliest upcoming reset
        updatePulseReset(activeAccs, nowMs);

        // 3. Reset cards concise count + earliest expiry
        const activeCards = state.cards.filter(c => !c.archived);
        const manualRem = activeCards.reduce((s, c) => s + Math.max(0, Number(c.remainingCount) || 0), 0);
        const obsCredits = state.observedResetCredits;
        const obsSum = obsCredits.reduce((s, c) => s + Math.max(0, nonEmptyNum(c.quantity) || 0), 0);

        let earliestExpMs = Infinity;
        let earliestExpRaw = "";
        for (const c of [...obsCredits, ...activeCards]) {
            const qty = "remainingCount" in c ? c.remainingCount : (nonEmptyNum(c.quantity) || 0);
            if (qty <= 0 || !c.expiresAt) continue;
            const ms = pc.isValidDateOnly(c.expiresAt)
                ? pc.parseInstant(c.expiresAt + "T23:59:59+08:00")
                : pc.parseInstant(c.expiresAt);
            if (Number.isFinite(ms) && ms < earliestExpMs) {
                earliestExpMs = ms;
                earliestExpRaw = c.expiresAt;
            }
        }
        const cardsVal = byId("pulse-cards-val");
        const cardsSub = byId("pulse-cards-sub");
        if (obsCredits.length && activeCards.length) {
            cardsVal.textContent = `观测 ${obsSum} · 手工 ${manualRem}`;
            cardsVal.dataset.tone = obsSum + manualRem > 0 ? "good" : "unknown";
        } else if (obsCredits.length) {
            cardsVal.textContent = `${obsSum} 张（观测）`;
            cardsVal.dataset.tone = obsSum > 0 ? "good" : "unknown";
        } else if (activeCards.length) {
            cardsVal.textContent = `${manualRem} 张（手工）`;
            cardsVal.dataset.tone = manualRem > 0 ? "good" : "unknown";
        } else {
            cardsVal.textContent = "0 张";
            cardsVal.dataset.tone = "unknown";
        }
        if (earliestExpRaw) {
            const expStamp = pc.isValidDateOnly(earliestExpRaw)
                ? `${earliestExpRaw} 到期`
                : `${formatBeijingShort(earliestExpMs, nowMs)} 到期`;
            const diffPart = !pc.isValidDateOnly(earliestExpRaw) && Number.isFinite(nowMs) && earliestExpMs > nowMs
                ? `（剩 ${formatDurationCompact(earliestExpMs - nowMs)}）`
                : "";
            cardsSub.textContent = `最近 ${expStamp}${diffPart}`;
        } else {
            cardsSub.textContent = obsCredits.length || activeCards.length ? "未填到期时间" : "暂无可用重置卡";
        }

        // 4. Weekly API-equivalent value summary (per-account attributed, NEVER cross-source summed!)
        const attributed = activeAccs.filter(a => a.valuedUsdNum !== null);
        const estimated = attributed.filter(a => a.estimateUsdNum !== null);
        const wkVal = byId("pulse-weekly-val");
        const wkSub = byId("pulse-weekly-sub");
        if (attributed.length) {
            const spentSum = attributed.reduce((s, a) => s + a.valuedUsdNum, 0);
            wkVal.textContent = `${formatUsd(spentSum)} 已用`;
            wkVal.dataset.tone = "";
            if (estimated.length) {
                const estVals = estimated.map(a => a.estimateUsdNum);
                const loE = Math.min(...estVals);
                const hiE = Math.max(...estVals);
                wkSub.textContent = `${attributed.length} 账号已归属 · 估整周 ${loE === hiE ? formatUsd(loE) : `${formatUsd(loE)}～${formatUsd(hiE)}`}`;
            } else {
                wkSub.textContent = `${attributed.length} 账号已归属计价 · 整周待估`;
            }
        } else {
            const r7 = state.weeklyValues.filter(v => v.rangeKind === "recent_7d" && nonEmptyNum(v.valuedUsd) !== null);
            wkVal.textContent = r7.length ? `近7天 ${r7.length} 产品` : "暂缺周值";
            wkVal.dataset.tone = "unknown";
            wkSub.textContent = r7.length ? "账号周窗待归属 · 下方见参考" : "等待本机用量与周窗配对";
        }
    }

    function updatePulseReset(accounts, nowMs) {
        let bestMs = Infinity;
        let bestAcc = null;
        let bestWinObj = null;
        let anyNeedsReview = false;

        for (const acc of accounts) {
            if (acc.archived) continue;
            if (acc.hasNeedsReview) anyNeedsReview = true;
            for (const ew of acc.enrichedWindows) {
                if (ew.win.archived) continue;
                const pres = computeResetPresentation(ew.win, nowMs);
                if (pres.state === "needs_review") anyNeedsReview = true;
                if (Number.isFinite(pres.targetMs) && pres.targetMs < bestMs) {
                    bestMs = pres.targetMs;
                    bestAcc = acc;
                    bestWinObj = {ew, pres};
                }
            }
        }

        const btn = byId("pulse-reset-btn");
        const val = byId("pulse-reset-val");
        const sub = byId("pulse-reset-sub");
        if (bestAcc && bestWinObj) {
            const prefix = bestWinObj.pres.state === "estimated" ? "预估 " : "";
            val.textContent = Number.isFinite(nowMs)
                ? `${prefix}${formatDurationCompact(bestMs - nowMs)}后`
                : bestWinObj.pres.stamp;
            val.dataset.tone = bestWinObj.pres.state === "estimated" ? "estimate" : "good";
            sub.textContent = `${bestAcc.displayName} · ${bestWinObj.ew.win.title} · ${bestWinObj.pres.stamp}`;
            btn.dataset.targetAcc = bestAcc.id;
            btn.disabled = false;
        } else if (anyNeedsReview) {
            val.textContent = "有窗口待核对";
            val.dataset.tone = "warn";
            sub.textContent = "已有重置点到期，请刷新复核";
            btn.dataset.targetAcc = "";
            btn.disabled = true;
        } else {
            val.textContent = state.loaded ? "暂无倒计时" : "—";
            val.dataset.tone = "unknown";
            sub.textContent = "未获取到未来重置时间";
            btn.dataset.targetAcc = "";
            btn.disabled = true;
        }
    }

    function tickLiveCountdowns() {
        if (!state.loaded) return;
        const nowMs = pc.getServerNowMs();
        for (const box of document.querySelectorAll("[data-live-reset-id]")) {
            const id = box.dataset.liveResetId;
            const kind = box.dataset.liveResetKind;
            const win = kind === "observed"
                ? state.observed.find(w => w.id === id)
                : state.windows.find(w => w.id === id);
            if (!win) continue;
            const pres = computeResetPresentation(win, nowMs);
            box.dataset.state = pres.state;
            const cdEl = box.querySelector(".sub-reset-cd");
            const atEl = box.querySelector(".sub-reset-at");
            if (cdEl) cdEl.textContent = pres.countdown;
            if (atEl) {
                atEl.textContent = pres.stamp;
                atEl.hidden = !pres.stamp;
                if (pres.fullStamp) atEl.title = pres.fullStamp;
            }
        }
        updatePulseReset(lastAccounts, nowMs);
    }

    /* ======================================================================
       Account Overview Card Renderer (Grafana Bar Gauge + GitHub Drilldown)
       ====================================================================== */

    function renderWindowGaugeRow(ew, nowMs) {
        const {win, isObserved, kind, usedPct, remPct, reset, timeProgress} = ew;
        const stale = isObserved && win.sourceStatus === "stale";
        const tone = usedPct !== null ? usageTone(usedPct) : "unknown";

        const row = pc.el("div", "sub-gauge-row");
        row.dataset.kind = kind;
        row.dataset.tone = tone;
        row.dataset.archived = String(Boolean(win.archived));
        if (stale) row.dataset.stale = "true";

        // Top line: Window kind pill + Title + Remaining/Used % readout + optional manual edit actions
        const top = pc.el("div", "sub-gauge-top");
        const labelGroup = pc.el("div", "sub-gauge-label-group");
        const kindTag = pc.el("span", "sub-win-kind", windowKindBadge(kind));
        kindTag.dataset.kind = kind;
        labelGroup.append(kindTag, pc.el("span", "sub-gauge-name", formatWindowTitle(win, kind)));
        if (kind === "subpool") {
            const sp = pc.el("span", "p-chip", "挂总池 · 不重复汇总");
            sp.dataset.kind = "dashed";
            labelGroup.append(sp);
        }
        if (stale) {
            const st = pc.el("span", "p-chip", "偏旧");
            st.dataset.tone = "warn";
            labelGroup.append(st);
        }
        if (!isObserved && win.archived) {
            labelGroup.append(pc.el("span", "p-chip", "已归档"));
        }
        top.append(labelGroup);

        const nums = pc.el("div", "sub-gauge-nums");
        if (usedPct !== null) {
            nums.append(
                pc.el("strong", "sub-gauge-rem", `剩 ${formatPctNumber(remPct)}`),
                pc.el("span", "sub-gauge-used", `已用 ${formatPctNumber(usedPct)}`)
            );
        } else {
            const remRaw = nonEmptyStr(win.effectiveRemaining);
            const usedRaw = nonEmptyStr(win.effectiveUsed);
            if (remRaw || usedRaw) {
                nums.append(
                    pc.el("strong", "sub-gauge-rem", remRaw ? `剩 ${pc.formatQuantity(remRaw, win.unit)}` : `已用 ${pc.formatQuantity(usedRaw, win.unit)}`)
                );
            } else {
                nums.append(pc.el("strong", "sub-gauge-rem", "未提供"));
            }
        }

        if (!isObserved && state.writable) {
            const eBtn = pc.el("button", "p-btn p-btn-ghost p-btn-xs", "编辑");
            eBtn.type = "button";
            eBtn.addEventListener("click", () => openWinEdit(win, eBtn));
            const aBtn = pc.el("button", "p-btn p-btn-ghost p-btn-xs", win.archived ? "恢复" : "归档");
            aBtn.type = "button";
            aBtn.addEventListener("click", () => toggleAiArchive("windows", win, win.archived ? "restore" : "archive", aBtn));
            nums.append(eBtn, aBtn);
        }
        top.append(nums);
        row.append(top);

        // Linear comparable SVG bar (only when percent-normalized or unit === "percent")
        if (usedPct !== null || win.unit === "percent") {
            row.append(createQuotaGaugeSvg(usedPct, {
                compact: kind !== "weekly",
                stale,
                timePct: timeProgress ? timeProgress.pct : null
            }));
        } else {
            // Non-percent window without total: show exact raw quantities honestly, never fabricate %
            const rawStrip = pc.el("div", "sub-raw-qty-strip");
            const remRaw = nonEmptyStr(win.effectiveRemaining);
            const usedRaw = nonEmptyStr(win.effectiveUsed);
            const totRaw = nonEmptyStr(win.total);
            rawStrip.append(
                pc.el("span", "", `剩余：${remRaw ? pc.formatQuantity(remRaw, win.unit) : "未提供"}`),
                pc.el("span", "", `已用：${usedRaw ? pc.formatQuantity(usedRaw, win.unit) : "未提供"}`),
                pc.el("span", "", `总量：${totRaw ? pc.formatQuantity(totRaw, win.unit) : "未提供"}`)
            );
            row.append(rawStrip);
        }

        // Bottom line: Time progress pace vs Live Beijing reset countdown & exact time
        const foot = pc.el("div", "sub-gauge-foot");
        if (timeProgress && kind === "weekly") {
            const pace = pc.el("span", "sub-gauge-pace");
            pace.append(pc.el("span", "sub-pace-dot"), document.createTextNode(`周期已过 ${formatPctNumber(timeProgress.pct)}`));
            if (usedPct !== null) {
                const diff = usedPct - timeProgress.pct;
                const tag = pc.el("span", "sub-pace-tag",
                    diff > 15 ? "消耗快于时间" : diff < -15 ? "余量充裕" : "节奏均衡"
                );
                if (diff > 15) tag.dataset.tone = "warn";
                else if (diff < -15) tag.dataset.tone = "good";
                pace.append(document.createTextNode(" · "), tag);
            }
            foot.append(pace);
        } else if (win.notes && !isObserved) {
            foot.append(pc.el("span", "sub-gauge-pace", win.notes));
        }

        const resetEl = pc.el("span", "sub-reset-inline");
        resetEl.dataset.state = reset.state;
        resetEl.dataset.liveResetId = win.id;
        resetEl.dataset.liveResetKind = isObserved ? "observed" : "manual";
        const cdEl = pc.el("span", "sub-reset-cd", reset.countdown);
        const atEl = pc.el("span", "sub-reset-at", reset.stamp);
        atEl.hidden = !reset.stamp;
        if (reset.fullStamp) atEl.title = reset.fullStamp;
        resetEl.append(cdEl, atEl);
        foot.append(resetEl);
        row.append(foot);

        return row;
    }

    function renderAccountWeeklyStrip(acc) {
        const row = acc.primaryWeek;
        if (!row) return null;

        const valuedNum = acc.valuedUsdNum;
        const estNum = acc.estimateUsdNum;
        const remEstNum = acc.remainingEstUsdNum;
        const loNum = nonEmptyNum(row.estimateLowerUsd);
        const hiNum = nonEmptyNum(row.estimateUpperUsd);

        const strip = pc.el("div", "sub-val-strip");
        if (valuedNum === null && estNum === null) strip.dataset.empty = "true";

        const top = pc.el("div", "sub-val-top");
        const kicker = pc.el("span", "sub-val-kicker");
        kicker.append(document.createTextNode("本周 API 等价值（USD）"));
        if (row.coverage === "local_bound" || row.reasonCode === "local_estimate") {
            kicker.append(pc.el("span", "sub-tag-map", "本机账号映射估算"));
        } else if (row.coverage === "all_clients") {
            kicker.append(pc.el("span", "sub-tag-real", "全客户端"));
        } else if (row.coverage) {
            kicker.append(pc.el("span", "sub-tag-map", COVERAGE_SHORT.get(row.coverage) || "覆盖待核"));
        }
        top.append(kicker);

        if (typeof row.unpricedCount === "number" && row.unpricedCount > 0) {
            const uChip = pc.el("span", "p-chip", `${row.unpricedCount} 条未计价`);
            uChip.dataset.tone = "warn";
            top.append(uChip);
        }
        strip.append(top);

        if (valuedNum === null && estNum === null) {
            strip.append(pc.el("p", "sub-pace-caption", row.reason || "当前暂无与该账号周窗绑定的已计价记录。"));
            return strip;
        }

        const cols = pc.el("div", "sub-val-cols");
        const makeCol = (label, badgeText, badgeCls, valueText, tone, subText, exactTitle) => {
            const box = pc.el("div", "sub-val-metric");
            const lbl = pc.el("span", "sub-val-label");
            lbl.append(document.createTextNode(label));
            if (badgeText) lbl.append(pc.el("span", badgeCls, badgeText));
            const num = pc.el("strong", "sub-val-num", valueText);
            if (tone) num.dataset.tone = tone;
            if (exactTitle) num.title = exactTitle;
            box.append(lbl, num);
            if (subText) box.append(pc.el("span", "sub-val-sub", subText));
            return box;
        };

        const reqSub = typeof row.coveredRequests === "number"
            ? `${formatInt(row.coveredRequests)} 次${typeof row.ccMatchedRequests === "number" ? ` · CC核对 ${formatInt(row.ccMatchedRequests)}` : ""}`
            : "";
        const rangeSub = loNum !== null && hiNum !== null ? formatUsdCompactRange(loNum, hiNum) : "";

        cols.append(
            makeCol("本周已用", "真实", "sub-tag-real", valuedNum !== null ? formatUsd(valuedNum) : "暂缺", valuedNum !== null ? "" : "unknown", reqSub, valuedNum !== null ? `USD ${row.valuedUsd}` : ""),
            makeCol("整周估算", "估算", "sub-tag-est", estNum !== null ? formatUsd(estNum) : "暂不可估", estNum !== null ? "estimate" : "unknown", rangeSub, estNum !== null ? `USD ${row.estimateUsd}${loNum !== null && hiNum !== null ? `（舍入区间 ${formatUsd(loNum)}～${formatUsd(hiNum)}）` : ""}` : ""),
            makeCol("剩余估值", "估算", "sub-tag-est", remEstNum !== null ? formatUsd(remEstNum) : "暂不可估", remEstNum !== null ? "good" : "unknown", "", remEstNum !== null ? `USD ${row.remainingEstimateUsd}` : "")
        );
        strip.append(cols);

        const bullet = createValueBulletSvg(valuedNum, estNum, loNum, hiNum);
        if (bullet) strip.append(bullet);

        if (hasSolUltrafastContext(acc, row)) {
            strip.append(pc.el("p", "sub-ultrafast-note",
                "6.2 Sol Ultrafast：API 价截至美西 2027-02-28 为×3（03-01起×6），Pro 套餐额度按×6 消耗；上方 % 为原生实测。"
            ));
        }

        return strip;
    }

    function renderAccountDrilldown(acc, nowMs) {
        const drill = pc.el("div", "sub-drill");
        drill.id = `drill-${acc.id}`;

        // Cycle switcher when an account has historical weekly windows
        const cycles = acc.allCycles;
        let selectedCycle = acc.primaryWeek || cycles[0] || null;
        if (cycles.length > 1) {
            const savedId = selectedWeekIdByAcc.get(acc.id);
            const found = cycles.find(c => c.id === savedId);
            if (found) selectedCycle = found;

            const bar = pc.el("div", "sub-cycle-bar");
            const tabs = pc.el("div", "sub-cycle-tabs");
            tabs.setAttribute("role", "group");
            tabs.setAttribute("aria-label", "切换周窗口周期");
            for (const cyc of cycles) {
                const startShort = cyc.windowStartAt ? pc.formatBeijingFull(cyc.windowStartAt, false).slice(5, 10) : "";
                const endShort = (cyc.closedAt || cyc.windowEndAt) ? pc.formatBeijingFull(cyc.closedAt || cyc.windowEndAt, false).slice(5, 10) : "";
                const amt = nonEmptyNum(cyc.valuedUsd) !== null ? ` · ${formatUsd(cyc.valuedUsd)}` : "";
                const tag = cyc.active !== false ? "当前周" : (cyc.closedAt ? "历史·提前重置" : "历史周");
                const btn = pc.el("button", "sub-cycle-btn", `${tag} (${startShort}～${endShort})${amt}`);
                btn.type = "button";
                btn.setAttribute("aria-pressed", String(selectedCycle && cyc.id === selectedCycle.id));
                btn.addEventListener("click", () => {
                    selectedWeekIdByAcc.set(acc.id, cyc.id);
                    renderAccounts();
                });
                tabs.append(btn);
            }
            bar.append(tabs);
            drill.append(bar);
        }

        if (selectedCycle) {
            const grid = pc.el("div", "sub-drill-grid");
            grid.append(
                createTimeSeriesPanel(selectedCycle, acc.id, nowMs),
                createModelAndBasisPanel(selectedCycle, acc)
            );
            drill.append(grid);
        } else {
            // Manual plan or observed account without weeklyValues: show clean provenance & notes
            const panel = pc.el("div", "sub-drill-panel");
            panel.append(pc.el("h4", "sub-panel-title", "账号来源与核对信息"));
            const dl = pc.el("dl", "sub-audit-dl");
            const rows = [];
            if (acc.kind === "manual" && acc.plan) {
                rows.push(["登记方式", "手工套餐台账"]);
                if (acc.plan.planName) rows.push(["套餐档位", acc.plan.planName]);
                const exp = pc.describeExpiry(acc.plan.endsAt, "套餐结束");
                rows.push(["到期时间", exp ? exp.text : "未填"]);
                if (acc.plan.notes) rows.push(["备注", acc.plan.notes]);
            } else {
                rows.push(["账号标识", acc.rawAlias || acc.displayName]);
                if (acc.checkedAt) rows.push(["最近核对", pc.formatBeijingFull(acc.checkedAt, false) + " 北京时间"]);
            }
            for (const ew of acc.enrichedWindows) {
                const src = ew.win.source || (ew.isObserved ? "官方观测" : "manual");
                const chk = ew.win.checkedAt ? pc.formatBeijingFull(ew.win.checkedAt, false) + " 北京时间" : "未填";
                rows.push([`窗口 · ${ew.win.title}`, `来源 ${src} · 核对 ${chk}${ew.win.sharedKey ? ` · 池 ${ew.win.sharedKey}` : ""}`]);
            }
            dl.replaceChildren(...rows.flatMap(([k, v]) => [pc.el("dt", "", k), pc.el("dd", "", v)]));
            panel.append(dl);
            drill.append(panel);
        }

        // Subordinate sub-pool weekly rows (e.g. 7 天 Fable with linkedPoolId)
        if (acc.subpoolWeeks.length) {
            const spPanel = pc.el("div", "sub-drill-panel");
            spPanel.append(pc.el("h4", "sub-panel-title", "挂载子池（已含于主池，不重复计入总周值）"));
            const dl = pc.el("dl", "sub-audit-dl");
            const spRows = acc.subpoolWeeks.map(sp => {
                const usedText = nonEmptyNum(sp.usedPercent) !== null ? `已用 ${formatPctNumber(nonEmptyNum(sp.usedPercent))}` : "占用未提供";
                const usdText = nonEmptyNum(sp.valuedUsd) !== null ? `已计价 ${formatUsd(sp.valuedUsd)}` : "无独立展开计价";
                return [`子池 ${sp.poolId.slice(0, 8)}`, `${usedText} · ${usdText} · 挂主池 ${sp.linkedPoolId.slice(0, 8)}`];
            });
            dl.replaceChildren(...spRows.flatMap(([k, v]) => [pc.el("dt", "", k), pc.el("dd", "", v)]));
            spPanel.append(dl);
            drill.append(spPanel);
        }

        return drill;
    }

    function renderAccountCard(acc, nowMs, spanOdd) {
        const expanded = expandedAccountIds.has(acc.id);
        const card = pc.el("article", "sub-acc-card");
        card.id = `acc-${acc.id.replace(/[^a-zA-Z0-9_-]/g, "_")}`;
        card.dataset.accountId = acc.id;
        card.dataset.provider = acc.provider;
        card.dataset.tone = acc.tone;
        card.dataset.expanded = String(expanded);
        card.dataset.archived = String(Boolean(acc.archived));
        if (spanOdd) card.dataset.spanOdd = "true";
        if (highlightAccountId === acc.id) card.dataset.highlight = "true";

        // 1. Account Header
        const head = pc.el("div", "sub-acc-head");
        const idWrap = pc.el("div", "sub-acc-id");
        const emblem = pc.el("span", "sub-acc-emblem", providerMark(acc.provider));
        emblem.dataset.provider = acc.provider;
        emblem.setAttribute("aria-hidden", "true");

        const titleWrap = pc.el("div", "sub-acc-title-wrap");
        const titleLine = pc.el("div", "sub-acc-title-line");
        const h3 = pc.el("h3", "sub-acc-name", acc.displayName);
        if (acc.rawAlias && acc.rawAlias !== acc.displayName) h3.title = acc.rawAlias;
        titleLine.append(h3);

        const planTier = nonEmptyStr(acc.plan?.planName);
        if (planTier && !acc.hideTierDuplicate) {
            titleLine.append(pc.el("span", "sub-plan-tier", planTier));
        }
        const provText = providerLabel(acc.provider);
        const titleAlreadyHasProv = acc.displayName.toLowerCase().includes(provText.toLowerCase())
            || planTier.toLowerCase().includes(provText.toLowerCase());
        if (!titleAlreadyHasProv) {
            const pChip = pc.el("span", "p-chip", provText);
            pChip.dataset.provider = acc.provider;
            titleLine.append(pChip);
        }
        if (acc.kind === "manual") {
            const mChip = pc.el("span", "p-chip", "已登记 · 未绑定观测");
            mChip.dataset.kind = "dashed";
            titleLine.append(mChip);
            if (acc.archived) titleLine.append(pc.el("span", "p-chip", "已归档"));
        }
        titleWrap.append(titleLine);

        const badges = pc.el("div", "sub-acc-badges");
        if (acc.resetCardCount > 0) {
            const expPart = acc.earliestCardExpiry
                ? ` · ${pc.isValidDateOnly(acc.earliestCardExpiry) ? acc.earliestCardExpiry : formatBeijingShort(acc.earliestCardExpiry, nowMs)} 到期`
                : "";
            const rcChip = pc.el("span", "p-chip", `重置卡 ${acc.resetCardCount} 张${expPart}`);
            rcChip.dataset.tone = "good";
            badges.append(rcChip);
        }
        if (acc.plan && acc.plan.endsAt) {
            const exp = pc.describeExpiry(acc.plan.endsAt, "套餐到期");
            if (exp) {
                const eChip = pc.el("span", "p-chip", exp.text);
                if (exp.tone !== "neutral") eChip.dataset.tone = exp.tone;
                badges.append(eChip);
            }
        }
        if (badges.childElementCount) titleWrap.append(badges);
        idWrap.append(emblem, titleWrap);

        const headRight = pc.el("div", "sub-acc-head-right");
        if (acc.primaryRemPct !== null) {
            const hr = pc.el("span", "sub-headroom-tag", `周余 ${formatPctNumber(acc.primaryRemPct)}`);
            hr.dataset.tone = usageTone(100 - acc.primaryRemPct);
            headRight.append(hr);
        } else if (acc.kind === "manual" && !acc.enrichedWindows.length) {
            const hr = pc.el("span", "sub-headroom-tag", "无实时额度");
            hr.dataset.tone = "unknown";
            headRight.append(hr);
        }
        if (acc.plan && state.writable) {
            if (!acc.plan.archived) {
                const addW = pc.el("button", "p-btn p-btn-xs", "+ 窗口");
                addW.type = "button";
                addW.addEventListener("click", () => openWinCreate(acc.plan.id, addW));
                headRight.append(addW);
            }
            const editP = pc.el("button", "p-btn p-btn-ghost p-btn-xs", "编辑");
            editP.type = "button";
            editP.addEventListener("click", () => openPlanEdit(acc.plan, editP));
            const arcP = pc.el("button", "p-btn p-btn-ghost p-btn-xs", acc.plan.archived ? "恢复" : "归档");
            arcP.type = "button";
            arcP.addEventListener("click", () => toggleAiArchive("plans", acc.plan, acc.plan.archived ? "restore" : "archive", arcP));
            headRight.append(editP, arcP);
        }
        head.append(idWrap, headRight);
        card.append(head);

        // 2 & 3. Comparable Linear Quota Bar Gauges + Integrated Weekly API Value Strip
        const bodySplit = pc.el("div", "sub-acc-body-split");
        if (acc.enrichedWindows.length) {
            const list = pc.el("div", "sub-gauge-list");
            for (const ew of acc.enrichedWindows) {
                list.append(renderWindowGaugeRow(ew, nowMs));
            }
            bodySplit.append(list);
        } else if (acc.kind === "manual" && acc.plan) {
            const infoBox = pc.el("div", "sub-unlinked-plan-box");
            infoBox.append(pc.el("strong", "sub-unlinked-plan-title", "实时剩余额度未接入（独立登记套餐）"));
            const noteLine = nonEmptyStr(acc.plan.notes)
                || "当前未绑定自动观测窗口，可按需手工添加额度窗口或查看下方近 7 天产品参考。";
            infoBox.append(pc.el("p", "sub-unlinked-plan-note", noteLine));
            if (acc.provider === "gemini") {
                const agRow = state.weeklyValues.find(r => r.rangeKind === "recent_7d" && r.provider === "gemini" && nonEmptyNum(r.valuedUsd) !== null);
                if (agRow) {
                    infoBox.append(pc.el("p", "sub-unlinked-plan-note",
                        `同期参考：Antigravity 近 7 天 T3 约 ${formatUsd(agRow.valuedUsd)} USD（独立统计，不代表本套餐实时剩余）。`
                    ));
                }
            }
            bodySplit.append(infoBox);
        }

        const valStrip = renderAccountWeeklyStrip(acc);
        if (valStrip) bodySplit.append(valStrip);
        card.append(bodySplit);

        // 4. Footer: Freshness + Sparkline preview + Clickable Drilldown Trigger
        const foot = pc.el("div", "sub-acc-foot");
        const meta = pc.el("div", "sub-acc-foot-meta");
        const metaParts = [];
        if (acc.checkedAt) metaParts.push(`${formatBeijingShort(acc.checkedAt, nowMs)} 核对`);
        const pw = acc.primaryWeek;
        const pts = pw ? normalizeSeriesPoints(pw) : [];
        const pctPtsCount = pts.filter(p => p.pct !== null).length;
        const usdPtsCount = pts.filter(p => p.usd !== null).length;
        const modelCount = Array.isArray(pw?.modelBreakdown) ? pw.modelBreakdown.length : 0;
        if (pts.length) metaParts.push(`${pts.length} 采样点`);
        if (modelCount) metaParts.push(`${modelCount} 模型`);
        if (acc.historicalWeeks.length) metaParts.push(`${acc.historicalWeeks.length} 历史周`);
        if (metaParts.length) meta.append(pc.el("span", "", metaParts.join(" · ")));

        const spark = pctPtsCount >= 2
            ? createMiniSparklineSvg(pts, "pct")
            : (usdPtsCount >= 2 ? createMiniSparklineSvg(pts, "usd") : null);
        if (spark) meta.append(spark);
        foot.append(meta);

        const detailBtn = pc.el("button", "sub-detail-btn", expanded ? "收起明细 ▴" : (pw ? "趋势 · 模型与依据 ▾" : "来源与详情 ▾"));
        detailBtn.type = "button";
        detailBtn.setAttribute("aria-expanded", String(expanded));
        detailBtn.setAttribute("aria-controls", `drill-${acc.id}`);
        detailBtn.addEventListener("click", () => {
            if (expandedAccountIds.has(acc.id)) expandedAccountIds.delete(acc.id);
            else expandedAccountIds.add(acc.id);
            renderAccounts();
        });
        foot.append(detailBtn);
        card.append(foot);

        // 5. Expanded Drilldown (Time Series + Model Mix + Audit Basis + Historical Weeks)
        if (expanded) {
            card.append(renderAccountDrilldown(acc, nowMs));
        }

        return card;
    }

    function updateProviderFilterCounts(accounts) {
        const counts = {all: accounts.length, gpt: 0, claude: 0, gemini: 0};
        for (const a of accounts) {
            if (counts[a.provider] !== undefined) counts[a.provider] += 1;
        }
        for (const badge of byId("provider-filter").querySelectorAll("[data-count-for]")) {
            const key = badge.dataset.countFor;
            badge.textContent = String(counts[key] ?? 0);
        }
    }

    function renderAccounts() {
        const root = byId("ai-accounts-root");
        if (!state.loaded) {
            root.replaceChildren(pc.el("p", "p-banner", state.error || "正在读取账号额度与周值…"));
            return;
        }
        const nowMs = pc.getServerNowMs();
        const allAccounts = buildAccountModels(nowMs);
        lastAccounts = allAccounts;

        updateProviderFilterCounts(allAccounts);
        renderPulseStrip(allAccounts, nowMs);

        const filtered = selectedProvider === "all"
            ? allAccounts
            : allAccounts.filter(a => a.provider === selectedProvider);
        const sorted = sortAccounts(filtered);

        if (!sorted.length) {
            const empty = pc.el("div", "p-empty-compact");
            const msg = selectedProvider === "gemini"
                ? "当前未接入 Gemini 网页或 Antigravity 实时剩余额度接口；下方可查看近 7 天 T3 消费参考，或手工登记套餐。"
                : selectedProvider === "all"
                    ? "尚未获取到自动观测窗口或手工登记的 AI 套餐。"
                    : `暂无 ${providerLabel(selectedProvider)} 账号记录。`;
            empty.append(pc.el("p", "", msg));
            if (state.writable) {
                const btn = pc.el("button", "p-btn p-btn-sm", `+ 登记 ${selectedProvider === "all" ? "AI" : providerLabel(selectedProvider)} 套餐`);
                btn.type = "button";
                btn.addEventListener("click", () => openPlanCreate(selectedProvider === "all" ? "gpt" : selectedProvider, btn));
                empty.append(btn);
            }
            root.replaceChildren(empty);
            return;
        }

        const grid = pc.el("div", "sub-account-grid");
        if (sorted.length === 1) grid.dataset.single = "true";
        const spanLastOdd = sorted.length >= 3 && sorted.length % 2 === 1 && !expandedAccountIds.size;
        grid.replaceChildren(...sorted.map((acc, idx) => renderAccountCard(acc, nowMs, spanLastOdd && idx === sorted.length - 1)));
        root.replaceChildren(grid);
    }

    /* ======================================================================
       Secondary Panel A: Concise Reset Cards Inventory & Collapsible History
       ====================================================================== */

    function renderResetCards() {
        const box = byId("reset-cards-body");
        if (!state.loaded) {
            box.replaceChildren(pc.el("p", "p-banner", state.error || "正在读取重置卡…"));
            return;
        }
        const nowMs = pc.getServerNowMs();
        const obsCredits = selectedProvider === "all"
            ? state.observedResetCredits
            : state.observedResetCredits.filter(c => c.provider === selectedProvider);
        const manualCards = state.cards.filter(c => {
            if (!showArchived && c.archived) return false;
            if (selectedProvider === "all") return true;
            const p = c.planId ? planById(c.planId) : null;
            return !p || p.provider === selectedProvider;
        });

        const frag = document.createDocumentFragment();
        const list = pc.el("div", "sub-rc-list");

        for (const c of obsCredits) {
            const row = pc.el("article", "sub-rc-row");
            const top = pc.el("div", "sub-rc-top");
            const info = pc.el("div", "sub-rc-info");
            const tl = pc.el("div", "sub-rc-title-line");
            const name = formatAccountDisplayName(c.product, c.provider, c.accountAlias, []);
            tl.append(pc.el("strong", "sub-rc-title", `${name} · ${c.title || "重置卡"}`));
            const provChip = pc.el("span", "p-chip", providerLabel(c.provider));
            if (pc.PROVIDER_MAP.has(c.provider)) provChip.dataset.provider = c.provider;
            const roPill = pc.el("span", "p-pill", c.sourceStatus === "stale" ? "只读 · 偏旧" : "只读观测");
            roPill.dataset.tone = c.sourceStatus === "stale" ? "warn" : "good";
            tl.append(provChip, roPill);
            info.append(tl);

            const qtyStr = nonEmptyStr(String(c.quantity ?? ""));
            const cnt = pc.el("div", "sub-rc-count");
            const numEl = pc.el("strong", "sub-rc-num", qtyStr ? `${qtyStr} 张` : "未知");
            if (qtyStr === "0") numEl.dataset.zero = "true";
            cnt.append(numEl, pc.el("span", "sub-rc-sub", "厂商观测"));
            top.append(info, cnt);
            row.append(top);

            const foot = pc.el("div", "sub-rc-foot");
            const exp = pc.describeExpiry(c.expiresAt, "到期");
            if (exp) {
                const chip = pc.el("span", "p-chip", exp.text);
                if (exp.tone !== "neutral") chip.dataset.tone = exp.tone;
                foot.append(chip);
            } else {
                foot.append(pc.el("span", "p-chip", "效期未提供"));
            }
            if (c.checkedAt) {
                foot.append(pc.el("span", "sub-rc-sub", `${formatBeijingShort(c.checkedAt, nowMs)} 核对`));
            }
            row.append(foot);
            list.append(row);
        }

        for (const c of manualCards) {
            const row = pc.el("article", "sub-rc-row");
            row.dataset.cardId = c.id;
            row.dataset.archived = String(Boolean(c.archived));

            const top = pc.el("div", "sub-rc-top");
            const info = pc.el("div", "sub-rc-info");
            const tl = pc.el("div", "sub-rc-title-line");
            tl.append(pc.el("strong", "sub-rc-title", c.title));
            const plan = c.planId ? planById(c.planId) : null;
            const win = c.windowId ? windowById(c.windowId) : null;
            if (plan) {
                const pcChip = pc.el("span", "p-chip", `${providerLabel(plan.provider)} · ${plan.alias}`);
                pcChip.dataset.provider = plan.provider;
                tl.append(pcChip);
            }
            if (win) tl.append(pc.el("span", "p-chip", win.title));
            if (c.archived) tl.append(pc.el("span", "p-chip", "已归档"));
            info.append(tl);

            const cnt = pc.el("div", "sub-rc-count");
            const numEl = pc.el("strong", "sub-rc-num", `${c.remainingCount} 张`);
            if (c.remainingCount <= 0) numEl.dataset.zero = "true";
            cnt.append(numEl, pc.el("span", "sub-rc-sub", `已用 ${c.usedCount} / 共 ${c.quantity}`));
            top.append(info, cnt);
            row.append(top);

            if (c.rules || c.notes) {
                row.append(pc.el("p", "p-item-notes", [c.rules ? `规则：${c.rules}` : "", c.notes].filter(Boolean).join(" · ")));
            }

            const foot = pc.el("div", "sub-rc-foot");
            const exp = pc.describeExpiry(c.expiresAt, "到期");
            if (exp) {
                const chip = pc.el("span", "p-chip", exp.text);
                if (exp.tone !== "neutral") chip.dataset.tone = exp.tone;
                foot.append(chip);
            } else {
                const chip = pc.el("span", "p-chip", "效期未填");
                chip.dataset.kind = "dashed";
                foot.append(chip);
            }
            if (state.writable) {
                const acts = pc.el("div", "p-row-actions");
                const useBtn = pc.el("button", "p-btn p-btn-primary p-btn-xs", "用 1 张");
                useBtn.type = "button";
                useBtn.disabled = c.archived || c.remainingCount <= 0;
                useBtn.addEventListener("click", () => openUseDialog(c, useBtn));
                const editBtn = pc.el("button", "p-btn p-btn-ghost p-btn-xs", "编辑");
                editBtn.type = "button";
                editBtn.addEventListener("click", () => openCardEdit(c, editBtn));
                const arcBtn = pc.el("button", "p-btn p-btn-ghost p-btn-xs", c.archived ? "恢复" : "归档");
                arcBtn.type = "button";
                arcBtn.addEventListener("click", () => toggleAiArchive("cards", c, c.archived ? "restore" : "archive", arcBtn));
                acts.append(useBtn, editBtn, arcBtn);
                foot.append(acts);
            }
            row.append(foot);
            list.append(row);
        }

        if (list.childElementCount) {
            frag.append(list);
        } else {
            const empty = pc.el("div", "p-empty-compact");
            empty.append(pc.el("p", "", "当前范围内暂无观测或手工重置卡。"));
            if (state.writable) {
                const btn = pc.el("button", "p-btn p-btn-xs", "+ 登记重置卡");
                btn.type = "button";
                btn.addEventListener("click", () => openCardCreate(btn));
                empty.append(btn);
            }
            frag.append(empty);
        }

        // Collapsible Use History inside Reset Cards card
        const usesDet = pc.el("details", "sub-inline-details");
        usesDet.open = openDetailsIds.has("rc-uses");
        usesDet.addEventListener("toggle", () => {
            if (usesDet.open) openDetailsIds.add("rc-uses");
            else openDetailsIds.delete("rc-uses");
        });
        usesDet.append(pc.el("summary", "", `用卡历史记录（${state.uses.length} 条）`));

        const usesBody = pc.el("div", "sub-inline-details-body");
        if (!state.uses.length) {
            usesBody.append(pc.el("p", "sub-pace-caption", "暂无用卡记录。"));
        } else {
            const ol = pc.el("ol", "p-uses-list");
            for (const u of state.uses) {
                const li = pc.el("li", "p-use-row");
                const c = cardById(u.cardId);
                const p = u.planId ? planById(u.planId) : null;
                const w = u.windowId ? windowById(u.windowId) : null;
                const main = pc.el("div", "p-use-main");
                const parts = [c ? c.title : "已登记重置卡"];
                if (p) parts.push(`${providerLabel(p.provider)} · ${p.alias}`);
                if (w) parts.push(w.title);
                main.append(pc.el("strong", "p-use-title", parts.join(" — ")));
                const metaParts = [];
                if (u.notes) metaParts.push(u.notes);
                if (u.recordedAt) metaParts.push(`登记于 ${pc.formatBeijingFull(u.recordedAt, true)} 北京时间`);
                if (metaParts.length) main.append(pc.el("span", "p-use-meta", metaParts.join(" · ")));
                li.append(main, pc.el("div", "p-use-time", `${pc.formatBeijingFull(u.usedAt, false) || "时间待核"} 北京时间`));
                ol.append(li);
            }
            usesBody.append(ol);
        }
        usesDet.append(usesBody);
        frag.append(usesDet);

        box.replaceChildren(frag);
    }

    /* ======================================================================
       Secondary Panel B: Rolling 7d Reference (T3 + CC Switch Independent)
       ====================================================================== */

    function renderIndependentReference() {
        const box = byId("independent-ref-body");
        if (!state.loaded) {
            box.replaceChildren(pc.el("p", "p-banner", state.error || "正在读取独立来源汇总…"));
            return;
        }
        const nowMs = pc.getServerNowMs();
        const frag = document.createDocumentFragment();

        // 1. T3 Rolling 7d Product Overview (strictly NOT summed with account windows or CC Switch!)
        const recentRows = state.weeklyValues
            .filter(r => r.rangeKind === "recent_7d")
            .filter(r => selectedProvider === "all" || r.provider === selectedProvider || r.provider === "unattributed")
            .sort((a, b) => (nonEmptyNum(b.valuedUsd) ?? -1) - (nonEmptyNum(a.valuedUsd) ?? -1));

        if (recentRows.length) {
            const maxUsd = Math.max(...recentRows.map(r => nonEmptyNum(r.valuedUsd) || 0), 0.01);
            const r7List = pc.el("div", "sub-r7-list");
            for (const row of recentRows) {
                const usd = nonEmptyNum(row.valuedUsd);
                const r7 = pc.el("div", "sub-r7-row");
                const rHead = pc.el("div", "sub-r7-head");
                const lead = pc.el("span", "sub-r7-lead");
                lead.append(pc.el("span", "sub-r7-name", productLabel(row.product, row.provider)));
                const pChip = pc.el("span", "p-chip", providerLabel(row.provider));
                if (pc.PROVIDER_MAP.has(row.provider)) pChip.dataset.provider = row.provider;
                lead.append(pChip);
                if (typeof row.unpricedCount === "number" && row.unpricedCount > 0) {
                    const uChip = pc.el("span", "p-chip", `${row.unpricedCount} 未计价`);
                    uChip.dataset.tone = "warn";
                    lead.append(uChip);
                }
                const amt = pc.el("strong", "sub-r7-amt", usd !== null ? `${formatUsd(usd)} USD` : "暂缺");
                if (usd !== null) amt.title = `USD ${row.valuedUsd}（T3 近 7 天产品同期总览）`;
                rHead.append(lead, amt);
                r7.append(rHead);

                const bar = pc.svgEl("svg", {
                    class: "sub-r7-svg",
                    viewBox: "0 0 240 8",
                    preserveAspectRatio: "none",
                    "aria-hidden": "true"
                });
                bar.append(pc.svgEl("rect", {class: "sub-bar-track", x: "0", y: "0", width: "240", height: "8", rx: "4"}));
                if (usd !== null && usd > 0) {
                    const fillCls = pc.PROVIDER_MAP.has(row.provider) ? `sub-r7-fill-${row.provider}` : "sub-r7-fill-other";
                    bar.append(pc.svgEl("rect", {
                        class: fillCls, x: "0", y: "0",
                        width: Math.max(4, (usd / maxUsd) * 240).toFixed(2), height: "8", rx: "4"
                    }));
                }
                r7.append(bar);
                r7List.append(r7);
            }
            frag.append(r7List);

            const sample = recentRows[0];
            if (sample.windowStartAt || sample.windowEndAt) {
                frag.append(pc.el("p", "sub-pace-caption",
                    `T3 统计区间：${formatRangeText(sample.windowStartAt, sample.windowEndAt)}（仅 T3 本机同期总览，非套餐周，不估整周）`
                ));
            }
        } else {
            frag.append(pc.el("p", "sub-pace-caption", "当前筛选范围内无 T3 近 7 天产品总览记录。"));
        }

        // 2. CC Switch Standalone Rolling 168h Strip (NEVER summed with T3!)
        const cc = state.ccSwitchUsage;
        if (cc && typeof cc === "object") {
            const ccWrap = pc.el("div", "sub-cc-strip");
            ccWrap.id = "cc-switch-card";

            const ccHead = pc.el("div", "sub-cc-head");
            const ccTitle = pc.el("div", "sub-acc-badges");
            ccTitle.append(pc.el("strong", "sub-panel-title", "本机 CC Switch 账本（近 168h）"));
            const stPill = pc.el("span", "p-pill", cc.status === "available" ? "正常" : cc.status === "stale" ? "偏旧" : "暂不可用");
            stPill.dataset.tone = cc.status === "available" ? "good" : cc.status === "stale" ? "warn" : "unknown";
            const sepChip = pc.el("span", "p-chip", "独立来源 · 不与 T3 相加");
            sepChip.dataset.kind = "dashed";
            ccTitle.append(stPill, sepChip);
            ccHead.append(ccTitle);
            ccWrap.append(ccHead);

            const products = (Array.isArray(cc.products) ? cc.products : [])
                .filter(p => selectedProvider === "all" || p.provider === selectedProvider);
            const activeProducts = products.filter(p => (p.successfulRequests || 0) > 0 || nonEmptyStr(p.pricedUsd));
            const zeroCount = products.length - activeProducts.length;

            if (activeProducts.length) {
                const items = pc.el("div", "sub-cc-items");
                for (const p of activeProducts) {
                    const row = pc.el("div", "sub-cc-item");
                    const left = pc.el("span", "sub-r7-lead");
                    left.append(pc.el("strong", "", p.title || productLabel(p.product, p.provider)));
                    if (typeof p.successfulRequests === "number") {
                        left.append(pc.el("span", "p-chip", `${formatInt(p.successfulRequests)} 次`));
                    }
                    if (typeof p.unpricedCount === "number" && p.unpricedCount > 0) {
                        const u = pc.el("span", "p-chip", `${p.unpricedCount} 未计价`);
                        u.dataset.tone = "warn";
                        left.append(u);
                    }
                    const usd = nonEmptyNum(p.pricedUsd);
                    const right = pc.el("strong", "sub-r7-amt", usd !== null ? `${formatUsd(usd)} USD` : "无可计价");
                    if (usd !== null) right.title = `USD ${p.pricedUsd}`;
                    row.append(left, right);
                    items.append(row);
                }
                ccWrap.append(items);
            }

            const zeroNote = zeroCount > 0
                ? `${activeProducts.length ? `其余 ${zeroCount} 项产品` : `当前 ${zeroCount} 项产品`}本期 0 次成功入账`
                : (!products.length ? "暂无 CC Switch 产品记录" : "");
            if (zeroNote) ccWrap.append(pc.el("p", "sub-pace-caption", zeroNote));

            // Expandable CC Switch provenance
            const det = pc.el("details", "sub-inline-details");
            det.open = openDetailsIds.has("cc-switch-details");
            det.addEventListener("toggle", () => {
                if (det.open) openDetailsIds.add("cc-switch-details");
                else openDetailsIds.delete("cc-switch-details");
            });
            det.append(pc.el("summary", "", `CC Switch 采集与价表说明${cc.collectedAt ? ` · ${formatBeijingShort(cc.collectedAt, nowMs)}` : ""}`));
            const dBody = pc.el("div", "sub-inline-details-body");
            const dl = pc.el("dl", "sub-audit-dl");
            const dRows = [
                ["统计窗口", formatRangeText(cc.rangeStartAt, cc.rangeEndAt)],
                ["投影采集", cc.collectedAt ? pc.formatBeijingFull(cc.collectedAt, true) + " 北京时间" : "未提供"],
                ["最近入账", cc.lastEventAt ? pc.formatBeijingFull(cc.lastEventAt, true) + " 北京时间" : "本期无入账"],
                ["价格依据", nonEmptyStr(cc.pricingSource) || "未提供"]
            ];
            if (Array.isArray(cc.notes) && cc.notes.length) {
                dRows.push(["口径说明", cc.notes.join("；")]);
            }
            dl.replaceChildren(...dRows.flatMap(([k, v]) => [pc.el("dt", "", k), pc.el("dd", "", v)]));
            dBody.append(dl);
            det.append(dBody);
            ccWrap.append(det);

            frag.append(ccWrap);
        }

        box.replaceChildren(frag);
    }

    /* ======================================================================
       Lower-Tier Collapsed Drawer 1: T3 Sources & Diagnostics
       ====================================================================== */

    function renderDiagnosticsDrawer() {
        const metaEl = byId("diagnostics-summary-meta");
        const body = byId("diagnostics-body");
        if (!state.loaded) {
            metaEl.textContent = "读取中";
            body.replaceChildren();
            return;
        }

        const t3 = state.t3Sources;
        const entries = t3 && Array.isArray(t3.entries) ? t3.entries : [];
        const okCount = entries.filter(e => e.sourceStatus === "available").length;
        const atText = t3?.collectedAt ? formatBeijingShort(t3.collectedAt, pc.getServerNowMs()) : "";
        metaEl.textContent = entries.length
            ? `${okCount}/${entries.length} 项已上报${atText ? ` · ${atText}` : ""}`
            : "查看计价与口径说明";

        const frag = document.createDocumentFragment();
        const rules = pc.el("div", "p-cross-note");
        rules.append(pc.el("span", "",
            "口径边界：AI 周值与近 7 天均为按模型用量折算的 API 等价 USD，非实付账单、非厂商承诺额度；未知值永不补 0；T3 与 CC Switch 独立统计不叠加；子池挂载总池不重复计入。"
        ));
        frag.append(rules);

        if (entries.length) {
            const sheet = pc.el("div", "p-sheet");
            for (const entry of entries) {
                const row = pc.el("div", "p-obs-row");
                const rHead = pc.el("div", "p-obs-head");
                const left = pc.el("div", "p-sub-title-line");
                left.append(pc.el("strong", "p-item-title", entry.title || productLabel(entry.product, entry.provider)));
                if (entry.provider) {
                    const pChip = pc.el("span", "p-chip", providerLabel(entry.provider));
                    if (pc.PROVIDER_MAP.has(entry.provider)) pChip.dataset.provider = entry.provider;
                    left.append(pChip);
                }
                if (entry.accountAlias) left.append(pc.el("span", "p-chip", entry.accountAlias));
                const sPill = pc.el("span", "p-pill",
                    entry.sourceStatus === "available" ? "已上报" : entry.sourceStatus === "stale" ? "偏旧" : "无额度读数"
                );
                sPill.dataset.tone = entry.sourceStatus === "available" ? "good" : entry.sourceStatus === "stale" ? "warn" : "unknown";
                left.append(sPill);
                rHead.append(left);
                const rightInfo = [];
                if (typeof entry.reportedWindowCount === "number") rightInfo.push(`${entry.reportedWindowCount} 窗口`);
                if (entry.checkedAt) rightInfo.push(`${pc.formatBeijingFull(entry.checkedAt, false)} 北京时间`);
                if (rightInfo.length) rHead.append(pc.el("span", "p-obs-time", rightInfo.join(" · ")));
                row.append(rHead);
                if (entry.reason) row.append(pc.el("p", "p-item-notes", entry.reason));
                sheet.append(row);
            }
            frag.append(sheet);
        }
        body.replaceChildren(frag);
    }

    /* ======================================================================
       Lower-Tier Collapsed Drawer 2: Legacy Non-AI Subscriptions (Multi-Currency)
       ====================================================================== */

    function renderLegacyDrawer() {
        const body = byId("legacy-body");
        if (legacy.loading) {
            body.replaceChildren(pc.el("p", "p-banner", "正在读取备用线路与非 AI 订阅记录…"));
            return;
        }
        if (legacy.error) {
            const p = pc.el("p", "p-banner", legacy.error);
            p.dataset.tone = "warn";
            body.replaceChildren(p);
            return;
        }
        if (!legacy.loaded) return;

        const frag = document.createDocumentFragment();

        const otherObs = legacy.observed.filter(r => r.id !== "codex-usage");
        if (otherObs.length) {
            frag.append(pc.el("h3", "p-section-title", "线路与非 AI 自动观测"));
            const sheet = pc.el("div", "p-sheet");
            for (const o of otherObs) {
                const row = pc.el("div", "p-obs-row");
                const head = pc.el("div", "p-obs-head");
                const titleLine = pc.el("div", "p-sub-title-line");
                titleLine.append(pc.el("strong", "p-item-title", o.title || o.id));
                if (o.source) titleLine.append(pc.el("span", "p-chip", o.source));
                head.append(titleLine);
                if (o.asOf) head.append(pc.el("span", "p-obs-time", `${pc.formatBeijingFull(o.asOf, false)} 北京时间`));
                row.append(head);
                if (o.detail) row.append(pc.el("p", "p-item-notes", o.detail));
                sheet.append(row);
            }
            frag.append(sheet);
        }

        const subHead = pc.el("div", "p-section-head");
        subHead.append(pc.el("h3", "p-section-title", `非 AI 实付订阅登记（${legacy.items.length} · 按原币种分计，不与 API 等价 USD 混算）`));
        if (legacy.writable) {
            const addBtn = pc.el("button", "p-btn p-btn-sm", "+ 登记非 AI 订阅");
            addBtn.type = "button";
            addBtn.addEventListener("click", () => openLegacyCreate(addBtn));
            subHead.append(addBtn);
        }
        frag.append(subHead);

        const activeItems = legacy.items.filter(i => !i.archived);
        const byCurrCycle = new Map();
        let unpriced = 0;
        for (const item of activeItems) {
            const p = nonEmptyStr(item.price);
            const cur = nonEmptyStr(item.currency);
            if (!p || !cur) {
                unpriced += 1;
                continue;
            }
            const scaled = pc.parseScaledDecimal(p, 4);
            if (scaled === null) {
                unpriced += 1;
                continue;
            }
            const key = `${cur}|${item.cycle || ""}`;
            byCurrCycle.set(key, (byCurrCycle.get(key) || 0n) + scaled);
        }
        if (byCurrCycle.size || unpriced) {
            const strip = pc.el("div", "sub-currency-strip");
            for (const [key, totalBig] of byCurrCycle.entries()) {
                const [cur, cyc] = key.split("|");
                const cycLabel = pc.CYCLE_MAP.get(cyc) || "周期未指定";
                const chip = pc.el("span", "p-chip", `实付 ${cur} ${pc.formatScaledDecimal(totalBig, 4)}（${cycLabel}）`);
                strip.append(chip);
            }
            if (unpriced) {
                const uChip = pc.el("span", "p-chip", `${unpriced} 项金额或币种未填（未计入合计）`);
                uChip.dataset.kind = "dashed";
                strip.append(uChip);
            }
            frag.append(strip);
        }

        if (!legacy.items.length) {
            const p = pc.el("p", "p-banner", "暂无非 AI 订阅记录。");
            p.dataset.tone = "info";
            frag.append(p);
        } else {
            const sheet = pc.el("div", "p-sheet");
            for (const item of legacy.items) {
                const row = pc.el("div", "p-sub-row");
                row.dataset.archived = String(Boolean(item.archived));
                const main = pc.el("div", "p-sub-main");
                const tl = pc.el("div", "p-sub-title-line");
                tl.append(pc.el("strong", "p-item-title", item.title));
                if (item.archived) tl.append(pc.el("span", "p-chip", "已归档"));
                if (item.url && pc.isValidHttpsUrl(item.url)) {
                    const a = pc.el("a", "p-ext-link", `${pc.formatUrlHost(item.url) || "管理页"} ↗`);
                    a.href = item.url;
                    a.target = "_blank";
                    a.rel = "noopener noreferrer";
                    tl.append(a);
                }
                main.append(tl);
                const meta = pc.el("div", "p-sub-meta");
                if (item.renewalDate) meta.append(pc.el("span", "", `续费日 ${item.renewalDate}`));
                if (item.notes) meta.append(pc.el("span", "", item.notes));
                if (meta.childElementCount) main.append(meta);

                const side = pc.el("div", "p-sub-side");
                const priceText = (item.price && item.currency)
                    ? `${item.currency} ${item.price}`
                    : item.price ? `${item.price}（币种未填）` : "金额未填";
                const cycText = item.cycle ? (pc.CYCLE_MAP.get(item.cycle) || "") : "";
                side.append(pc.el("strong", "p-item-title", cycText ? `${priceText} / ${cycText}` : priceText));

                if (legacy.writable) {
                    const acts = pc.el("div", "p-row-actions");
                    const eBtn = pc.el("button", "p-btn p-btn-ghost p-btn-xs", "编辑");
                    eBtn.type = "button";
                    eBtn.addEventListener("click", () => openLegacyEdit(item, eBtn));
                    const aBtn = pc.el("button", "p-btn p-btn-ghost p-btn-xs", item.archived ? "恢复" : "归档");
                    aBtn.type = "button";
                    aBtn.addEventListener("click", () => toggleLegacyArchive(item, item.archived ? "restore" : "archive", aBtn));
                    acts.append(eBtn, aBtn);
                    side.append(acts);
                }
                row.append(main, side);
                sheet.append(row);
            }
            frag.append(sheet);
        }

        const cross = pc.el("div", "p-cross-note");
        cross.append(pc.el("span", "", "云账户赠金、Colab CU 与服务器费用不作固定订阅月费统计。"));
        const link = pc.el("a", "", "前往 VPS 费用面板 →");
        link.href = "/#assets";
        cross.append(link);
        frag.append(cross);

        body.replaceChildren(frag);
    }

    async function loadLegacy() {
        if (legacy.loading) return;
        legacy.loading = true;
        renderLegacyDrawer();
        try {
            const res = await pc.apiGet(LEGACY_API);
            if (!res.ok || !res.data) {
                legacy.error = res.message;
                legacy.loaded = false;
            } else {
                legacy.loaded = true;
                legacy.error = "";
                legacy.writable = res.data.writable === true;
                legacy.items = Array.isArray(res.data.items) ? res.data.items : [];
                legacy.observed = Array.isArray(res.data.observed) ? res.data.observed : [];
            }
        } finally {
            legacy.loading = false;
            renderLegacyDrawer();
        }
    }

    /* ======================================================================
       Access State, Hash Deep-Linking & Full Render
       ====================================================================== */

    function renderAccess() {
        const pill = byId("sub-access-pill");
        const writeBar = byId("sub-write-actions");
        const addCardInline = byId("btn-add-card-inline");
        const addWinBtn = byId("btn-add-window");
        const toggleArchBtn = byId("toggle-archived");

        const hasArchived = state.plans.some(p => p.archived)
            || state.windows.some(w => w.archived)
            || state.cards.some(c => c.archived);
        toggleArchBtn.hidden = !hasArchived;
        toggleArchBtn.setAttribute("aria-pressed", String(showArchived));
        toggleArchBtn.textContent = showArchived ? "隐藏归档" : "显示归档";

        if (state.authFailed) {
            pill.textContent = "需重新验证";
            pill.dataset.tone = "bad";
            writeBar.hidden = true;
            addCardInline.hidden = true;
            return;
        }
        if (!state.loaded) {
            pill.textContent = "读取中";
            pill.dataset.tone = "unknown";
            writeBar.hidden = true;
            addCardInline.hidden = true;
            return;
        }
        if (state.writable) {
            pill.textContent = "已配对 · 可编辑";
            pill.dataset.tone = "good";
            writeBar.hidden = false;
            addCardInline.hidden = false;
            const hasActivePlan = state.plans.some(p => !p.archived);
            addWinBtn.disabled = !hasActivePlan;
            addWinBtn.title = hasActivePlan ? "" : "请先登记至少一个有效 AI 套餐";
        } else {
            pill.textContent = "只读模式";
            pill.dataset.tone = "unknown";
            writeBar.hidden = true;
            addCardInline.hidden = true;
        }
    }

    function renderAll() {
        renderAccess();
        renderAccounts();
        renderResetCards();
        renderIndependentReference();
        renderDiagnosticsDrawer();
    }

    function setProviderFilter(prov) {
        if (!["all", "gpt", "claude", "gemini"].includes(prov)) return;
        selectedProvider = prov;
        for (const b of byId("provider-filter").querySelectorAll("[data-provider]")) {
            b.setAttribute("aria-pressed", String(b.dataset.provider === prov));
        }
        renderAccounts();
        renderResetCards();
        renderIndependentReference();
    }

    function applyHashRoute() {
        const hash = (window.location.hash || "").toLowerCase();
        if (hash === "#provider-gpt") setProviderFilter("gpt");
        else if (hash === "#provider-claude") setProviderFilter("claude");
        else if (hash === "#provider-gemini") setProviderFilter("gemini");
        else if (hash === "#reset-cards") {
            const el = byId("reset-cards");
            if (el) el.scrollIntoView({behavior: "smooth", block: "start"});
        }
    }

    function jumpToAccount(accId) {
        if (!accId) return;
        if (selectedProvider !== "all") {
            const found = lastAccounts.find(a => a.id === accId);
            if (found && found.provider !== selectedProvider) setProviderFilter("all");
        }
        highlightAccountId = accId;
        renderAccounts();
        const card = document.querySelector(`[data-account-id="${CSS.escape(accId)}"]`);
        if (card) {
            card.scrollIntoView({behavior: "smooth", block: "center"});
            const btn = card.querySelector(".sub-detail-btn");
            if (btn) btn.focus({preventScroll: true});
        }
        window.setTimeout(() => {
            if (highlightAccountId === accId) {
                highlightAccountId = "";
                const c = document.querySelector(`[data-account-id="${CSS.escape(accId)}"]`);
                if (c) delete c.dataset.highlight;
            }
        }, 2000);
    }

    /* ======================================================================
       Dual-Mode Date / Beijing Datetime Helper
       ====================================================================== */

    function setDualTimeMode(prefix, mode) {
        const isDate = mode === "date";
        const dateBtn = byId(`${prefix}-mode-date`);
        const timeBtn = byId(`${prefix}-mode-time`);
        const dateInput = byId(prefix === "plan-ends" ? "plan-f-endsAt-date" : "card-f-expiresAt-date");
        const dtInput = byId(prefix === "plan-ends" ? "plan-f-endsAt-dt" : "card-f-expiresAt-dt");
        dateBtn.setAttribute("aria-pressed", String(isDate));
        timeBtn.setAttribute("aria-pressed", String(!isDate));
        dateInput.hidden = !isDate;
        dtInput.hidden = isDate;
        if (prefix === "plan-ends") planForm.endsMode = mode;
        else cardForm.expMode = mode;
    }

    function populateDualTime(prefix, rawVal) {
        const dateInput = byId(prefix === "plan-ends" ? "plan-f-endsAt-date" : "card-f-expiresAt-date");
        const dtInput = byId(prefix === "plan-ends" ? "plan-f-endsAt-dt" : "card-f-expiresAt-dt");
        dateInput.value = "";
        dtInput.value = "";
        if (!rawVal) {
            setDualTimeMode(prefix, "date");
            return;
        }
        if (pc.isValidDateOnly(rawVal)) {
            setDualTimeMode(prefix, "date");
            dateInput.value = rawVal;
        } else {
            setDualTimeMode(prefix, "time");
            dtInput.value = pc.formatBeijingInputValue(rawVal, true);
        }
    }

    function readDualTime(prefix) {
        const mode = prefix === "plan-ends" ? planForm.endsMode : cardForm.expMode;
        const dateInput = byId(prefix === "plan-ends" ? "plan-f-endsAt-date" : "card-f-expiresAt-date");
        const dtInput = byId(prefix === "plan-ends" ? "plan-f-endsAt-dt" : "card-f-expiresAt-dt");
        if (mode === "date") {
            const v = dateInput.value.trim();
            if (!v) return {value: "", error: ""};
            return pc.isValidDateOnly(v) ? {value: v, error: ""} : {value: "", error: "请选择有效的 YYYY-MM-DD 日期。"};
        }
        const v = dtInput.value.trim();
        if (!v) return {value: "", error: ""};
        const iso = pc.parseBeijingInputToIso(v);
        return iso ? {value: iso, error: ""} : {value: "", error: "请选择有效的北京时间日期与时刻。"};
    }

    /* ======================================================================
       1. Plan Create / Edit & Conflict
       ====================================================================== */

    function clearPlanErrors() {
        for (const id of ["plan-f-provider", "plan-f-alias", "plan-f-planName", "plan-f-endsAt", "plan-f-notes"]) {
            setFieldErr(id, "");
        }
        setDlgBanner("plan-form-banner", "");
    }

    function openPlanCreate(defaultProvider, trigger) {
        if (!state.writable) return;
        Object.assign(planForm, {mode: "create", id: "", version: 0, reqId: "", reqHash: "", conflict: null});
        byId("plan-dialog-title").textContent = "登记 AI 套餐";
        byId("plan-form-submit").textContent = "登记套餐";
        byId("plan-conflict").hidden = true;
        byId("plan-f-provider").value = pc.PROVIDER_MAP.has(defaultProvider) ? defaultProvider : "gpt";
        byId("plan-f-alias").value = "";
        byId("plan-f-planName").value = "";
        populateDualTime("plan-ends", "");
        byId("plan-f-notes").value = "";
        clearPlanErrors();
        planDlg.open(trigger);
        byId("plan-f-alias").focus();
    }

    function openPlanEdit(plan, trigger) {
        if (!state.writable) return;
        Object.assign(planForm, {mode: "update", id: plan.id, version: plan.version, conflict: null});
        byId("plan-dialog-title").textContent = "编辑 AI 套餐";
        byId("plan-form-submit").textContent = "保存修改";
        byId("plan-conflict").hidden = true;
        byId("plan-f-provider").value = plan.provider || "gpt";
        byId("plan-f-alias").value = plan.alias || "";
        byId("plan-f-planName").value = plan.planName || "";
        populateDualTime("plan-ends", plan.endsAt || "");
        byId("plan-f-notes").value = plan.notes || "";
        clearPlanErrors();
        planDlg.open(trigger);
        byId("plan-f-alias").focus();
    }

    function renderPlanConflictDl(dl, item) {
        const rows = [
            ["版本", `v${item.version}（${item.archived ? "已归档" : "有效"}）`],
            ["供应商", providerLabel(item.provider)],
            ["别名", item.alias || "（空）"],
            ["档位名称", item.planName || "（未填）"],
            ["套餐结束", item.endsAt || "（未填）"],
            ["备注", item.notes || "（未填）"]
        ];
        dl.replaceChildren(...rows.flatMap(([k, v]) => [pc.el("dt", "", k), pc.el("dd", "", v)]));
    }

    async function submitPlanForm(event) {
        event.preventDefault();
        if (submitting) return;
        clearPlanErrors();
        const ends = readDualTime("plan-ends");
        const item = {
            provider: byId("plan-f-provider").value,
            alias: pc.normalizeSingleLine(byId("plan-f-alias").value),
            planName: pc.normalizeSingleLine(byId("plan-f-planName").value),
            endsAt: ends.value,
            notes: pc.normalizeSingleLine(byId("plan-f-notes").value)
        };
        let valid = true;
        if (!pc.PROVIDER_MAP.has(item.provider)) { setFieldErr("plan-f-provider", "请选择供应商。"); valid = false; }
        if (!item.alias) { setFieldErr("plan-f-alias", "请填写账号或套餐别名。"); valid = false; }
        else if (pc.hasControlChars(item.alias) || pc.hasSecretPattern(item.alias)) { setFieldErr("plan-f-alias", "含不支持字符或疑似凭据。"); valid = false; }
        if (item.planName && (pc.hasControlChars(item.planName) || pc.hasSecretPattern(item.planName))) { setFieldErr("plan-f-planName", "含不支持字符或疑似凭据。"); valid = false; }
        if (ends.error) { setFieldErr("plan-f-endsAt", ends.error); valid = false; }
        if (item.notes && (pc.hasControlChars(item.notes) || pc.hasSecretPattern(item.notes))) { setFieldErr("plan-f-notes", "备注含不支持字符或疑似凭据。"); valid = false; }
        if (!valid) return;

        let payload;
        if (planForm.mode === "create") {
            const h = JSON.stringify(item);
            if (!planForm.reqId || planForm.reqHash !== h) {
                planForm.reqId = pc.makeUuid();
                planForm.reqHash = h;
            }
            payload = {collection: "plans", action: "create", requestId: planForm.reqId, item};
        } else {
            payload = {collection: "plans", action: "update", id: planForm.id, version: planForm.version, item};
        }

        submitting = true;
        byId("plan-form-submit").disabled = true;
        try {
            const res = await pc.apiPost(AI_API, payload);
            if (res.ok && res.data?.item) {
                upsert(state.plans, res.data.item);
                planForm.reqId = "";
                planForm.reqHash = "";
                planDlg.close();
                setBanner(planForm.mode === "create" ? "已登记 AI 套餐。" : "已更新 AI 套餐。", "good");
                renderAll();
                return;
            }
            if (res.status === 409 && res.error === "version_conflict" && res.data?.item) {
                planForm.conflict = res.data.item;
                upsert(state.plans, res.data.item);
                renderAll();
                renderPlanConflictDl(byId("plan-conflict-dl"), res.data.item);
                byId("plan-conflict").hidden = false;
                setDlgBanner("plan-form-banner", "服务器已更新，请核对后决定采用或保留草稿重提。", "warn");
                return;
            }
            if (res.status === 403) {
                state.writable = false;
                renderAll();
                setDlgBanner("plan-form-banner", res.message, "warn");
                return;
            }
            setDlgBanner("plan-form-banner", res.message, "bad");
        } finally {
            submitting = false;
            byId("plan-form-submit").disabled = false;
        }
    }

    /* ======================================================================
       2. Allowance Window Create / Edit & Conflict
       ====================================================================== */

    function populateWinPlanOptions(selectedId, locked) {
        const select = byId("win-f-planId");
        const candidates = state.plans.filter(p => !p.archived || p.id === selectedId);
        select.replaceChildren(...candidates.map(p => {
            const opt = document.createElement("option");
            opt.value = p.id;
            opt.textContent = `${providerLabel(p.provider)} · ${p.alias}${p.planName ? ` (${p.planName})` : ""}${p.archived ? " [已归档]" : ""}`;
            return opt;
        }));
        if (selectedId) select.value = selectedId;
        select.disabled = Boolean(locked);
    }

    function clearWinErrors() {
        for (const id of ["win-f-planId", "win-f-title", "win-f-unit", "win-f-qty", "win-f-intervalMinutes",
            "win-f-nextResetAt", "win-f-anchorAt", "win-f-sharedKey", "win-f-source", "win-f-checkedAt", "win-f-notes"]) {
            setFieldErr(id, "");
        }
        setDlgBanner("win-form-banner", "");
    }

    function openWinCreate(defaultPlanId, trigger) {
        if (!state.writable) return;
        const activePlans = state.plans.filter(p => !p.archived);
        if (!activePlans.length) {
            setBanner("请先登记至少一个 AI 套餐，再添加额度窗口。", "warn");
            return;
        }
        Object.assign(winForm, {mode: "create", id: "", version: 0, reqId: "", reqHash: "", conflict: null});
        byId("win-dialog-title").textContent = "添加额度窗口";
        byId("win-form-submit").textContent = "添加窗口";
        byId("win-conflict").hidden = true;
        populateWinPlanOptions(defaultPlanId || activePlans[0].id, false);
        byId("win-f-title").value = "";
        byId("win-f-unit").value = "percent";
        byId("win-f-total").value = "";
        byId("win-f-used").value = "";
        byId("win-f-remaining").value = "";
        byId("win-f-period").value = "";
        byId("win-f-intervalMinutes").value = "";
        byId("win-f-nextResetAt").value = "";
        byId("win-f-anchorAt").value = "";
        byId("win-f-sharedKey").value = "";
        byId("win-f-source").value = "";
        byId("win-f-checkedAt").value = "";
        byId("win-f-notes").value = "";
        clearWinErrors();
        winDlg.open(trigger);
        byId("win-f-title").focus();
    }

    function openWinEdit(win, trigger) {
        if (!state.writable) return;
        Object.assign(winForm, {mode: "update", id: win.id, version: win.version, conflict: null});
        byId("win-dialog-title").textContent = "编辑额度窗口";
        byId("win-form-submit").textContent = "保存修改";
        byId("win-conflict").hidden = true;
        populateWinPlanOptions(win.planId, true);
        byId("win-f-title").value = win.title || "";
        byId("win-f-unit").value = win.unit || "percent";
        byId("win-f-total").value = win.total || "";
        byId("win-f-used").value = win.used || "";
        byId("win-f-remaining").value = win.remaining || "";
        byId("win-f-period").value = win.period || "";
        byId("win-f-intervalMinutes").value = win.intervalMinutes || "";
        byId("win-f-nextResetAt").value = pc.formatBeijingInputValue(win.nextResetAt, true);
        byId("win-f-anchorAt").value = pc.formatBeijingInputValue(win.anchorAt, true);
        byId("win-f-sharedKey").value = win.sharedKey || "";
        byId("win-f-source").value = win.source || "";
        byId("win-f-checkedAt").value = pc.formatBeijingInputValue(win.checkedAt, true);
        byId("win-f-notes").value = win.notes || "";
        clearWinErrors();
        winDlg.open(trigger);
        byId("win-f-title").focus();
    }

    function renderWinConflictDl(dl, item) {
        const rows = [
            ["版本", `v${item.version}（${item.archived ? "已归档" : "有效"}）`],
            ["窗口名称", item.title || "（空）"],
            ["单位与数值", `${item.unit} · 总量:${item.total || "空"} 已用:${item.used || "空"} 剩余:${item.remaining || "空"}`],
            ["周期", `${pc.PERIOD_MAP.get(item.period) || "未指定"}${item.intervalMinutes ? ` (${item.intervalMinutes}分)` : ""}`],
            ["下次重置", item.nextResetAt ? pc.formatBeijingFull(item.nextResetAt, true) + " 北京时间" : "（未填）"],
            ["共享标识", item.sharedKey || "（未填）"],
            ["来源与核对", `${item.source || "manual"} · ${item.checkedAt ? pc.formatBeijingFull(item.checkedAt, true) : "未填"}`]
        ];
        dl.replaceChildren(...rows.flatMap(([k, v]) => [pc.el("dt", "", k), pc.el("dd", "", v)]));
    }

    async function submitWinForm(event) {
        event.preventDefault();
        if (submitting) return;
        clearWinErrors();

        const nextResetRaw = byId("win-f-nextResetAt").value.trim();
        const anchorRaw = byId("win-f-anchorAt").value.trim();
        const checkedRaw = byId("win-f-checkedAt").value.trim();
        const nextResetIso = nextResetRaw ? pc.parseBeijingInputToIso(nextResetRaw) : "";
        const anchorIso = anchorRaw ? pc.parseBeijingInputToIso(anchorRaw) : "";
        const checkedIso = checkedRaw ? pc.parseBeijingInputToIso(checkedRaw) : "";

        const item = {
            planId: byId("win-f-planId").value,
            title: pc.normalizeSingleLine(byId("win-f-title").value),
            unit: byId("win-f-unit").value,
            total: pc.normalizeSingleLine(byId("win-f-total").value),
            used: pc.normalizeSingleLine(byId("win-f-used").value),
            remaining: pc.normalizeSingleLine(byId("win-f-remaining").value),
            period: byId("win-f-period").value,
            intervalMinutes: pc.normalizeSingleLine(byId("win-f-intervalMinutes").value),
            anchorAt: anchorIso,
            nextResetAt: nextResetIso,
            sharedKey: pc.normalizeSingleLine(byId("win-f-sharedKey").value),
            source: pc.normalizeSingleLine(byId("win-f-source").value),
            checkedAt: checkedIso,
            notes: pc.normalizeSingleLine(byId("win-f-notes").value)
        };

        let valid = true;
        if (!item.planId) { setFieldErr("win-f-planId", "请选择所属套餐。"); valid = false; }
        if (!item.title) { setFieldErr("win-f-title", "请填写窗口名称。"); valid = false; }
        else if (pc.hasControlChars(item.title) || pc.hasSecretPattern(item.title)) { setFieldErr("win-f-title", "含不支持字符或疑似凭据。"); valid = false; }
        if (!pc.UNIT_MAP.has(item.unit)) { setFieldErr("win-f-unit", "请选择单位。"); valid = false; }

        for (const val of [item.total, item.used, item.remaining]) {
            if (!val) continue;
            if (!pc.isValidDecimal(val)) {
                setFieldErr("win-f-qty", "额度数值须为非负数字（最多 6 位小数），未知请留空。");
                valid = false;
                break;
            }
            if (item.unit === "percent" && Number(val) > 100) {
                setFieldErr("win-f-qty", "百分比单位的数值不能超过 100。");
                valid = false;
                break;
            }
        }
        if (item.intervalMinutes) {
            if (!pc.isValidInteger(item.intervalMinutes) || Number(item.intervalMinutes) < 1 || Number(item.intervalMinutes) > 525600) {
                setFieldErr("win-f-intervalMinutes", "周期分钟数须为 1 至 525600 的整数。");
                valid = false;
            }
        }
        if (nextResetRaw && !nextResetIso) { setFieldErr("win-f-nextResetAt", "时间格式无效。"); valid = false; }
        if (anchorRaw && !anchorIso) { setFieldErr("win-f-anchorAt", "时间格式无效。"); valid = false; }
        if (checkedRaw && !checkedIso) { setFieldErr("win-f-checkedAt", "时间格式无效。"); valid = false; }
        if (item.sharedKey && (pc.hasControlChars(item.sharedKey) || pc.hasSecretPattern(item.sharedKey))) { setFieldErr("win-f-sharedKey", "含不支持字符或疑似凭据。"); valid = false; }
        if (item.source && (pc.hasControlChars(item.source) || pc.hasSecretPattern(item.source))) { setFieldErr("win-f-source", "含不支持字符或疑似凭据。"); valid = false; }
        if (item.notes && (pc.hasControlChars(item.notes) || pc.hasSecretPattern(item.notes))) { setFieldErr("win-f-notes", "含不支持字符或疑似凭据。"); valid = false; }
        if (!valid) return;

        let payload;
        if (winForm.mode === "create") {
            const h = JSON.stringify(item);
            if (!winForm.reqId || winForm.reqHash !== h) {
                winForm.reqId = pc.makeUuid();
                winForm.reqHash = h;
            }
            payload = {collection: "windows", action: "create", requestId: winForm.reqId, item};
        } else {
            payload = {collection: "windows", action: "update", id: winForm.id, version: winForm.version, item};
        }

        submitting = true;
        byId("win-form-submit").disabled = true;
        try {
            const res = await pc.apiPost(AI_API, payload);
            if (res.ok && res.data?.item) {
                winForm.reqId = "";
                winForm.reqHash = "";
                winDlg.close();
                setBanner(winForm.mode === "create" ? "已添加额度窗口。" : "已保存窗口修改。", "good");
                await refresh();
                return;
            }
            if (res.status === 409 && res.error === "version_conflict" && res.data?.item) {
                winForm.conflict = res.data.item;
                renderWinConflictDl(byId("win-conflict-dl"), res.data.item);
                byId("win-conflict").hidden = false;
                setDlgBanner("win-form-banner", "服务器已更新，请核对后选择采用或保留草稿重提。", "warn");
                await refresh();
                return;
            }
            if (res.status === 403) {
                state.writable = false;
                renderAll();
                setDlgBanner("win-form-banner", res.message, "warn");
                return;
            }
            setDlgBanner("win-form-banner", res.message, "bad");
        } finally {
            submitting = false;
            byId("win-form-submit").disabled = false;
        }
    }

    /* ======================================================================
       3. Reset Card Create / Edit & Conflict
       ====================================================================== */

    function populateCardLinkOptions(selectedPlanId, selectedWinId) {
        const planSel = byId("card-f-planId");
        const plans = state.plans.filter(p => !p.archived || p.id === selectedPlanId);
        planSel.replaceChildren(
            (() => { const o = document.createElement("option"); o.value = ""; o.textContent = "不绑定套餐"; return o; })(),
            ...plans.map(p => {
                const o = document.createElement("option");
                o.value = p.id;
                o.textContent = `${providerLabel(p.provider)} · ${p.alias}${p.archived ? " [已归档]" : ""}`;
                return o;
            })
        );
        planSel.value = selectedPlanId || "";
        refreshCardWindowOptions(selectedPlanId || "", selectedWinId || "");
    }

    function refreshCardWindowOptions(planId, selectedWinId) {
        const winSel = byId("card-f-windowId");
        const wins = state.windows.filter(w => {
            if (w.archived && w.id !== selectedWinId) return false;
            if (planId && w.planId !== planId) return false;
            return true;
        });
        winSel.replaceChildren(
            (() => { const o = document.createElement("option"); o.value = ""; o.textContent = "不绑定窗口"; return o; })(),
            ...wins.map(w => {
                const p = planById(w.planId);
                const o = document.createElement("option");
                o.value = w.id;
                o.textContent = p ? `${p.alias} / ${w.title}` : w.title;
                return o;
            })
        );
        winSel.value = wins.some(w => w.id === selectedWinId) ? selectedWinId : "";
    }

    function clearCardErrors() {
        for (const id of ["card-f-title", "card-f-quantity", "card-f-expiresAt", "card-f-rules", "card-f-notes"]) {
            setFieldErr(id, "");
        }
        setDlgBanner("card-form-banner", "");
    }

    function openCardCreate(trigger) {
        if (!state.writable) return;
        Object.assign(cardForm, {mode: "create", id: "", version: 0, reqId: "", reqHash: "", conflict: null});
        byId("card-dialog-title").textContent = "登记重置卡";
        byId("card-form-submit").textContent = "登记重置卡";
        byId("card-conflict").hidden = true;
        byId("card-f-title").value = "";
        byId("card-f-quantity").value = "1";
        populateCardLinkOptions("", "");
        populateDualTime("card-exp", "");
        byId("card-f-rules").value = "";
        byId("card-f-notes").value = "";
        clearCardErrors();
        cardDlg.open(trigger);
        byId("card-f-title").focus();
    }

    function openCardEdit(card, trigger) {
        if (!state.writable) return;
        Object.assign(cardForm, {mode: "update", id: card.id, version: card.version, conflict: null});
        byId("card-dialog-title").textContent = "编辑重置卡";
        byId("card-form-submit").textContent = "保存修改";
        byId("card-conflict").hidden = true;
        byId("card-f-title").value = card.title || "";
        byId("card-f-quantity").value = card.quantity || "0";
        populateCardLinkOptions(card.planId || "", card.windowId || "");
        populateDualTime("card-exp", card.expiresAt || "");
        byId("card-f-rules").value = card.rules || "";
        byId("card-f-notes").value = card.notes || "";
        clearCardErrors();
        cardDlg.open(trigger);
        byId("card-f-title").focus();
    }

    function renderCardConflictDl(dl, item) {
        const rows = [
            ["版本", `v${item.version}（${item.archived ? "已归档" : "有效"}）`],
            ["名称", item.title || "（空）"],
            ["库存", `剩余 ${item.remainingCount} / 总计 ${item.quantity}（已用 ${item.usedCount}）`],
            ["有效期", item.expiresAt || "（未填）"],
            ["规则", item.rules || "（未填）"],
            ["备注", item.notes || "（未填）"]
        ];
        dl.replaceChildren(...rows.flatMap(([k, v]) => [pc.el("dt", "", k), pc.el("dd", "", v)]));
    }

    async function submitCardForm(event) {
        event.preventDefault();
        if (submitting) return;
        clearCardErrors();

        const exp = readDualTime("card-exp");
        let planId = byId("card-f-planId").value;
        const windowId = byId("card-f-windowId").value;
        if (windowId && !planId) {
            const w = windowById(windowId);
            if (w) planId = w.planId;
        }
        const item = {
            planId,
            windowId,
            title: pc.normalizeSingleLine(byId("card-f-title").value),
            quantity: pc.normalizeSingleLine(byId("card-f-quantity").value),
            expiresAt: exp.value,
            rules: pc.normalizeSingleLine(byId("card-f-rules").value),
            notes: pc.normalizeSingleLine(byId("card-f-notes").value)
        };

        let valid = true;
        if (!item.title) { setFieldErr("card-f-title", "请填写重置卡名称。"); valid = false; }
        else if (pc.hasControlChars(item.title) || pc.hasSecretPattern(item.title)) { setFieldErr("card-f-title", "含不支持字符或疑似凭据。"); valid = false; }
        if (!pc.isValidInteger(item.quantity)) { setFieldErr("card-f-quantity", "请填写非负整数。"); valid = false; }
        if (exp.error) { setFieldErr("card-f-expiresAt", exp.error); valid = false; }
        if (item.rules && (pc.hasControlChars(item.rules) || pc.hasSecretPattern(item.rules))) { setFieldErr("card-f-rules", "含不支持字符或疑似卡密/凭据。"); valid = false; }
        if (item.notes && (pc.hasControlChars(item.notes) || pc.hasSecretPattern(item.notes))) { setFieldErr("card-f-notes", "含不支持字符或疑似卡密/凭据。"); valid = false; }
        if (!valid) return;

        let payload;
        if (cardForm.mode === "create") {
            const h = JSON.stringify(item);
            if (!cardForm.reqId || cardForm.reqHash !== h) {
                cardForm.reqId = pc.makeUuid();
                cardForm.reqHash = h;
            }
            payload = {collection: "cards", action: "create", requestId: cardForm.reqId, item};
        } else {
            payload = {collection: "cards", action: "update", id: cardForm.id, version: cardForm.version, item};
        }

        submitting = true;
        byId("card-form-submit").disabled = true;
        try {
            const res = await pc.apiPost(AI_API, payload);
            if (res.ok && res.data?.item) {
                upsert(state.cards, res.data.item);
                cardForm.reqId = "";
                cardForm.reqHash = "";
                cardDlg.close();
                setBanner(cardForm.mode === "create" ? "已登记重置卡。" : "已保存重置卡修改。", "good");
                renderAll();
                return;
            }
            if (res.status === 409 && res.error === "version_conflict" && res.data?.item) {
                cardForm.conflict = res.data.item;
                upsert(state.cards, res.data.item);
                renderAll();
                renderCardConflictDl(byId("card-conflict-dl"), res.data.item);
                byId("card-conflict").hidden = false;
                setDlgBanner("card-form-banner", "服务器版本已更新，请核对最新剩余张数与字段。", "warn");
                return;
            }
            if (res.status === 403) {
                state.writable = false;
                renderAll();
                setDlgBanner("card-form-banner", res.message, "warn");
                return;
            }
            setDlgBanner("card-form-banner", res.message, "bad");
        } finally {
            submitting = false;
            byId("card-form-submit").disabled = false;
        }
    }

    /* ======================================================================
       4. Record 1 Reset Card Use
       ====================================================================== */

    function fillServerNowInto(inputId, bannerId) {
        const nowMs = pc.getServerNowMs();
        if (!Number.isFinite(nowMs)) {
            setDlgBanner(bannerId, "尚未完成服务器校时，请先点击刷新或手动选择北京时间。", "warn");
            return false;
        }
        const floored = Math.floor(nowMs / 1000) * 1000;
        byId(inputId).value = pc.formatBeijingInputValue(floored, true);
        setDlgBanner(bannerId, "");
        return true;
    }

    function openUseDialog(card, trigger) {
        if (!state.writable || card.archived || card.remainingCount <= 0) return;
        Object.assign(useForm, {cardId: card.id, version: card.version, reqId: "", reqHash: ""});
        byId("use-card-summary").textContent = `${card.title} · 当前剩余 ${card.remainingCount} 张（已用 ${card.usedCount} / 总计 ${card.quantity}）`;
        setFieldErr("use-f-usedAt", "");
        setFieldErr("use-f-notes", "");
        setDlgBanner("use-form-banner", "");
        const nowMs = pc.getServerNowMs();
        byId("use-f-usedAt").value = Number.isFinite(nowMs)
            ? pc.formatBeijingInputValue(Math.floor(nowMs / 1000) * 1000, true)
            : "";
        byId("use-f-notes").value = "";
        useDlg.open(trigger);
        byId("use-f-usedAt").focus();
    }

    async function submitUseForm(event) {
        event.preventDefault();
        if (submitting) return;
        setFieldErr("use-f-usedAt", "");
        setFieldErr("use-f-notes", "");
        setDlgBanner("use-form-banner", "");

        const rawUsed = byId("use-f-usedAt").value.trim();
        const usedAt = pc.parseBeijingInputToIso(rawUsed);
        const notes = pc.normalizeSingleLine(byId("use-f-notes").value);
        let valid = true;
        if (!usedAt) {
            setFieldErr("use-f-usedAt", "请选择有效的使用时间（北京时间）。");
            valid = false;
        } else {
            const nowMs = pc.getServerNowMs();
            const parsed = pc.parseInstant(usedAt);
            if (Number.isFinite(nowMs) && Number.isFinite(parsed) && parsed > nowMs + 1000) {
                setFieldErr("use-f-usedAt", "使用时间不能晚于当前服务器时间。");
                valid = false;
            }
        }
        if (notes && (pc.hasControlChars(notes) || pc.hasSecretPattern(notes))) {
            setFieldErr("use-f-notes", "备注含不支持字符或疑似卡密/凭据。");
            valid = false;
        }
        if (!valid) return;

        const hash = JSON.stringify({cardId: useForm.cardId, version: useForm.version, usedAt, notes});
        if (!useForm.reqId || useForm.reqHash !== hash) {
            useForm.reqId = pc.makeUuid();
            useForm.reqHash = hash;
        }

        submitting = true;
        byId("use-form-submit").disabled = true;
        try {
            const res = await pc.apiPost(AI_API, {
                collection: "cards",
                action: "use",
                id: useForm.cardId,
                version: useForm.version,
                requestId: useForm.reqId,
                usedAt,
                notes
            });
            if (res.ok && res.data?.item) {
                upsert(state.cards, res.data.item);
                if (res.data.use) {
                    const idx = state.uses.findIndex(u => u.id === res.data.use.id);
                    if (idx >= 0) state.uses[idx] = res.data.use;
                    else state.uses.unshift(res.data.use);
                    state.uses.sort((a, b) => (pc.parseInstant(b.usedAt) || 0) - (pc.parseInstant(a.usedAt) || 0));
                }
                useDlg.close();
                setBanner(`已记录使用 1 张「${res.data.item.title}」，剩余 ${res.data.item.remainingCount} 张。`, "good");
                renderAll();
                return;
            }
            if (res.status === 409 && res.error === "version_conflict" && res.data?.item) {
                const srv = res.data.item;
                upsert(state.cards, srv);
                renderAll();
                useForm.version = srv.version;
                useForm.reqId = "";
                useForm.reqHash = "";
                byId("use-card-summary").textContent = `${srv.title} · 最新剩余 ${srv.remainingCount} 张（已用 ${srv.usedCount} / 总计 ${srv.quantity}）`;
                setDlgBanner("use-form-banner", srv.remainingCount > 0 && !srv.archived
                    ? "该重置卡已被其他操作更新，已刷新版本号。请确认剩余张数后再次提交。"
                    : "该重置卡已被更新且当前无可用张数，无法扣减。", "warn");
                return;
            }
            if (res.status === 403) {
                state.writable = false;
                renderAll();
                setDlgBanner("use-form-banner", res.message, "warn");
                return;
            }
            setDlgBanner("use-form-banner", res.message, "bad");
        } finally {
            submitting = false;
            byId("use-form-submit").disabled = false;
        }
    }

    /* ======================================================================
       5. Archive / Restore with 409 Conflict Dialog
       ====================================================================== */

    async function toggleAiArchive(collection, item, action, trigger) {
        if (submitting || !state.writable) return;
        submitting = true;
        if (trigger) trigger.disabled = true;
        try {
            const res = await pc.apiPost(AI_API, {collection, action, id: item.id, version: item.version});
            if (res.ok && res.data?.item) {
                setBanner(action === "archive" ? "已归档记录。" : "已恢复记录。", "good");
                await refresh();
                return;
            }
            if (res.status === 409 && res.error === "version_conflict" && res.data?.item) {
                const srv = res.data.item;
                await refresh();
                stateConflict = {api: AI_API, collection, action, serverItem: srv};
                byId("ai-sc-desc").textContent = `执行「${action === "archive" ? "归档" : "恢复"}」时服务器版本已变为 v${srv.version}。`;
                if (collection === "plans") renderPlanConflictDl(byId("ai-sc-dl"), srv);
                else if (collection === "windows") renderWinConflictDl(byId("ai-sc-dl"), srv);
                else renderCardConflictDl(byId("ai-sc-dl"), srv);
                byId("ai-sc-retry").textContent = action === "archive" ? "按最新版本继续归档" : "按最新版本继续恢复";
                scDlg.open(trigger);
                return;
            }
            if (res.status === 403) {
                state.writable = false;
                renderAll();
            }
            setBanner(res.message, "warn");
        } finally {
            submitting = false;
            if (trigger) trigger.disabled = false;
        }
    }

    /* ======================================================================
       6. Legacy Non-AI Subscription CRUD (Secondary Drawer)
       ====================================================================== */

    function clearLegacyErrors() {
        for (const id of ["leg-f-title", "leg-f-price", "leg-f-currency", "leg-f-renewalDate", "leg-f-url", "leg-f-notes"]) {
            setFieldErr(id, "");
        }
        setDlgBanner("legacy-form-banner", "");
    }

    function openLegacyCreate(trigger) {
        if (!legacy.writable) return;
        Object.assign(legForm, {mode: "create", id: "", version: 0, reqId: "", reqHash: "", conflict: null});
        byId("legacy-dialog-title").textContent = "登记非 AI 订阅";
        byId("legacy-form-submit").textContent = "保存";
        byId("legacy-conflict").hidden = true;
        for (const id of ["leg-f-title", "leg-f-price", "leg-f-currency", "leg-f-cycle", "leg-f-renewalDate", "leg-f-url", "leg-f-notes"]) {
            byId(id).value = "";
        }
        clearLegacyErrors();
        legDlg.open(trigger);
        byId("leg-f-title").focus();
    }

    function openLegacyEdit(item, trigger) {
        if (!legacy.writable) return;
        Object.assign(legForm, {mode: "update", id: item.id, version: item.version, conflict: null});
        byId("legacy-dialog-title").textContent = "编辑非 AI 订阅";
        byId("legacy-form-submit").textContent = "保存修改";
        byId("legacy-conflict").hidden = true;
        byId("leg-f-title").value = item.title || "";
        byId("leg-f-price").value = item.price || "";
        byId("leg-f-currency").value = item.currency || "";
        byId("leg-f-cycle").value = item.cycle || "";
        byId("leg-f-renewalDate").value = item.renewalDate || "";
        byId("leg-f-url").value = item.url || "";
        byId("leg-f-notes").value = item.notes || "";
        clearLegacyErrors();
        legDlg.open(trigger);
        byId("leg-f-title").focus();
    }

    function renderLegacyConflictDl(dl, item) {
        const rows = [
            ["版本", `v${item.version}（${item.archived ? "已归档" : "有效"}）`],
            ["名称", item.title || "（空）"],
            ["金额/币种/账期", `${item.currency || ""} ${item.price || "未填"} · ${pc.CYCLE_MAP.get(item.cycle) || "未指定"}`],
            ["续费日期", item.renewalDate || "（未填）"],
            ["链接", item.url || "（未填）"],
            ["备注", item.notes || "（未填）"]
        ];
        dl.replaceChildren(...rows.flatMap(([k, v]) => [pc.el("dt", "", k), pc.el("dd", "", v)]));
    }

    async function submitLegacyForm(event) {
        event.preventDefault();
        if (submitting) return;
        clearLegacyErrors();

        const item = {
            title: pc.normalizeSingleLine(byId("leg-f-title").value),
            price: pc.normalizeSingleLine(byId("leg-f-price").value),
            currency: pc.normalizeSingleLine(byId("leg-f-currency").value).toUpperCase(),
            cycle: byId("leg-f-cycle").value,
            renewalDate: byId("leg-f-renewalDate").value.trim(),
            url: pc.normalizeSingleLine(byId("leg-f-url").value),
            notes: pc.normalizeSingleLine(byId("leg-f-notes").value)
        };
        let valid = true;
        if (!item.title) { setFieldErr("leg-f-title", "请填写项目名称。"); valid = false; }
        if (item.price && !pc.isValidPrice(item.price)) { setFieldErr("leg-f-price", "金额须为非负数字（最多 4 位小数）或留空。"); valid = false; }
        if (item.currency && !pc.isValidCurrency(item.currency)) { setFieldErr("leg-f-currency", "币种须为 3 位字母（如 USD）或留空。"); valid = false; }
        if (item.renewalDate && !pc.isValidDateOnly(item.renewalDate)) { setFieldErr("leg-f-renewalDate", "请选择有效日期。"); valid = false; }
        if (item.url && !pc.isValidHttpsUrl(item.url)) { setFieldErr("leg-f-url", "须以 https:// 开头且不含 ?、# 或空格。"); valid = false; }
        if (item.notes && (pc.hasControlChars(item.notes) || pc.hasSecretPattern(item.notes))) { setFieldErr("leg-f-notes", "含不支持字符或疑似凭据。"); valid = false; }
        if (!valid) return;

        let payload;
        if (legForm.mode === "create") {
            const h = JSON.stringify(item);
            if (!legForm.reqId || legForm.reqHash !== h) {
                legForm.reqId = pc.makeUuid();
                legForm.reqHash = h;
            }
            payload = {action: "create", requestId: legForm.reqId, item};
        } else {
            payload = {action: "update", id: legForm.id, version: legForm.version, item};
        }

        submitting = true;
        byId("legacy-form-submit").disabled = true;
        try {
            const res = await pc.apiPost(LEGACY_API, payload);
            if (res.ok && res.data?.item) {
                upsert(legacy.items, res.data.item);
                legForm.reqId = "";
                legForm.reqHash = "";
                legDlg.close();
                renderLegacyDrawer();
                return;
            }
            if (res.status === 409 && res.error === "version_conflict" && res.data?.item) {
                legForm.conflict = res.data.item;
                upsert(legacy.items, res.data.item);
                renderLegacyDrawer();
                renderLegacyConflictDl(byId("legacy-conflict-dl"), res.data.item);
                byId("legacy-conflict").hidden = false;
                setDlgBanner("legacy-form-banner", "服务器已更新，请核对后再提交。", "warn");
                return;
            }
            if (res.status === 403) {
                legacy.writable = false;
                renderLegacyDrawer();
                setDlgBanner("legacy-form-banner", res.message, "warn");
                return;
            }
            setDlgBanner("legacy-form-banner", res.message, "bad");
        } finally {
            submitting = false;
            byId("legacy-form-submit").disabled = false;
        }
    }

    async function toggleLegacyArchive(item, action, trigger) {
        if (submitting || !legacy.writable) return;
        submitting = true;
        if (trigger) trigger.disabled = true;
        try {
            const res = await pc.apiPost(LEGACY_API, {action, id: item.id, version: item.version});
            if (res.ok && res.data?.item) {
                upsert(legacy.items, res.data.item);
                renderLegacyDrawer();
                return;
            }
            if (res.status === 409 && res.error === "version_conflict" && res.data?.item) {
                const srv = res.data.item;
                upsert(legacy.items, srv);
                renderLegacyDrawer();
                stateConflict = {api: LEGACY_API, collection: null, action, serverItem: srv};
                byId("ai-sc-desc").textContent = `执行「${action === "archive" ? "归档" : "恢复"}」时服务器版本已变为 v${srv.version}。`;
                renderLegacyConflictDl(byId("ai-sc-dl"), srv);
                byId("ai-sc-retry").textContent = action === "archive" ? "按最新版本继续归档" : "按最新版本继续恢复";
                scDlg.open(trigger);
                return;
            }
            setBanner(res.message, "warn");
        } finally {
            submitting = false;
            if (trigger) trigger.disabled = false;
        }
    }

    /* ======================================================================
       Data Fetching & Event Wiring
       ====================================================================== */

    async function refresh() {
        if (loading) return;
        loading = true;
        byId("sub-reload").disabled = true;
        try {
            const res = await pc.apiGet(AI_API);
            if (!res.ok || !res.data) {
                state.authFailed = res.status === 401;
                state.error = res.message;
                setBanner(res.message, res.status === 401 ? "bad" : "warn");
                renderAll();
                return;
            }
            state.loaded = true;
            state.authFailed = false;
            state.error = "";
            state.writable = res.data.writable === true;
            state.plans = Array.isArray(res.data.plans) ? res.data.plans : [];
            state.windows = Array.isArray(res.data.windows) ? res.data.windows : [];
            state.cards = Array.isArray(res.data.cards) ? res.data.cards : [];
            state.uses = Array.isArray(res.data.uses) ? res.data.uses : [];
            state.observed = Array.isArray(res.data.observed) ? res.data.observed : [];
            state.observedResetCredits = Array.isArray(res.data.observedResetCredits) ? res.data.observedResetCredits : [];
            state.weeklyValues = Array.isArray(res.data.weeklyValues) ? res.data.weeklyValues : [];
            state.t3Sources = res.data.t3Sources && typeof res.data.t3Sources === "object" ? res.data.t3Sources : null;
            state.ccSwitchUsage = res.data.ccSwitchUsage && typeof res.data.ccSwitchUsage === "object" ? res.data.ccSwitchUsage : null;

            if (byId("sub-banner").dataset.tone !== "good") {
                setBanner("");
            }
            renderAll();
            if (byId("legacy-drawer").open) {
                await loadLegacy();
            }
        } finally {
            loading = false;
            byId("sub-reload").disabled = false;
        }
    }

    pc.initClock();

    byId("sub-reload").addEventListener("click", refresh);
    byId("btn-add-plan").addEventListener("click", e => openPlanCreate(selectedProvider !== "all" ? selectedProvider : "gpt", e.currentTarget));
    byId("btn-add-window").addEventListener("click", e => openWinCreate("", e.currentTarget));
    byId("btn-add-card").addEventListener("click", e => openCardCreate(e.currentTarget));
    byId("btn-add-card-inline").addEventListener("click", e => openCardCreate(e.currentTarget));

    byId("pulse-best-btn").addEventListener("click", e => jumpToAccount(e.currentTarget.dataset.targetAcc));
    byId("pulse-reset-btn").addEventListener("click", e => jumpToAccount(e.currentTarget.dataset.targetAcc));

    for (const btn of byId("provider-filter").querySelectorAll("[data-provider]")) {
        btn.addEventListener("click", () => setProviderFilter(btn.dataset.provider));
    }

    for (const btn of byId("sort-filter").querySelectorAll("[data-sort]")) {
        btn.addEventListener("click", () => {
            selectedSort = btn.dataset.sort;
            for (const b of byId("sort-filter").querySelectorAll("[data-sort]")) {
                b.setAttribute("aria-pressed", String(b === btn));
            }
            renderAccounts();
        });
    }

    byId("toggle-archived").addEventListener("click", () => {
        showArchived = !showArchived;
        renderAll();
    });

    byId("legacy-drawer").addEventListener("toggle", () => {
        if (byId("legacy-drawer").open && !legacy.loaded) loadLegacy();
    });

    window.addEventListener("hashchange", applyHashRoute);

    // Dual-mode date/datetime buttons
    byId("plan-ends-mode-date").addEventListener("click", () => setDualTimeMode("plan-ends", "date"));
    byId("plan-ends-mode-time").addEventListener("click", () => setDualTimeMode("plan-ends", "time"));
    byId("card-exp-mode-date").addEventListener("click", () => setDualTimeMode("card-exp", "date"));
    byId("card-exp-mode-time").addEventListener("click", () => setDualTimeMode("card-exp", "time"));

    // Plan Dialog wiring
    byId("plan-dialog-close").addEventListener("click", () => planDlg.close());
    byId("plan-form-cancel").addEventListener("click", () => planDlg.close());
    byId("plan-form").addEventListener("submit", submitPlanForm);
    byId("plan-conflict-adopt").addEventListener("click", () => {
        if (!planForm.conflict) return;
        const srv = planForm.conflict;
        planForm.version = srv.version;
        byId("plan-f-provider").value = srv.provider || "gpt";
        byId("plan-f-alias").value = srv.alias || "";
        byId("plan-f-planName").value = srv.planName || "";
        populateDualTime("plan-ends", srv.endsAt || "");
        byId("plan-f-notes").value = srv.notes || "";
        planForm.conflict = null;
        byId("plan-conflict").hidden = true;
        setDlgBanner("plan-form-banner", "已采用服务器最新版本。", "good");
    });
    byId("plan-conflict-keep").addEventListener("click", () => {
        if (!planForm.conflict) return;
        planForm.version = planForm.conflict.version;
        planForm.conflict = null;
        byId("plan-conflict").hidden = true;
        setDlgBanner("plan-form-banner", "已保留你的草稿并更新版本号，确认后点击「保存修改」。", "info");
    });

    // Window Dialog wiring
    byId("win-dialog-close").addEventListener("click", () => winDlg.close());
    byId("win-form-cancel").addEventListener("click", () => winDlg.close());
    byId("win-form").addEventListener("submit", submitWinForm);
    byId("win-fill-now").addEventListener("click", () => fillServerNowInto("win-f-checkedAt", "win-form-banner"));
    byId("win-conflict-adopt").addEventListener("click", () => {
        if (!winForm.conflict) return;
        const srv = winForm.conflict;
        winForm.version = srv.version;
        byId("win-f-title").value = srv.title || "";
        byId("win-f-unit").value = srv.unit || "percent";
        byId("win-f-total").value = srv.total || "";
        byId("win-f-used").value = srv.used || "";
        byId("win-f-remaining").value = srv.remaining || "";
        byId("win-f-period").value = srv.period || "";
        byId("win-f-intervalMinutes").value = srv.intervalMinutes || "";
        byId("win-f-nextResetAt").value = pc.formatBeijingInputValue(srv.nextResetAt, true);
        byId("win-f-anchorAt").value = pc.formatBeijingInputValue(srv.anchorAt, true);
        byId("win-f-sharedKey").value = srv.sharedKey || "";
        byId("win-f-source").value = srv.source || "";
        byId("win-f-checkedAt").value = pc.formatBeijingInputValue(srv.checkedAt, true);
        byId("win-f-notes").value = srv.notes || "";
        winForm.conflict = null;
        byId("win-conflict").hidden = true;
        setDlgBanner("win-form-banner", "已采用服务器最新版本。", "good");
    });
    byId("win-conflict-keep").addEventListener("click", () => {
        if (!winForm.conflict) return;
        winForm.version = winForm.conflict.version;
        winForm.conflict = null;
        byId("win-conflict").hidden = true;
        setDlgBanner("win-form-banner", "已保留你的草稿并更新版本号，确认后点击「保存修改」。", "info");
    });

    // Card Dialog wiring
    byId("card-dialog-close").addEventListener("click", () => cardDlg.close());
    byId("card-form-cancel").addEventListener("click", () => cardDlg.close());
    byId("card-form").addEventListener("submit", submitCardForm);
    byId("card-f-planId").addEventListener("change", () => {
        refreshCardWindowOptions(byId("card-f-planId").value, byId("card-f-windowId").value);
    });
    byId("card-f-windowId").addEventListener("change", () => {
        const wid = byId("card-f-windowId").value;
        if (wid && !byId("card-f-planId").value) {
            const w = windowById(wid);
            if (w) byId("card-f-planId").value = w.planId;
        }
    });
    byId("card-conflict-adopt").addEventListener("click", () => {
        if (!cardForm.conflict) return;
        const srv = cardForm.conflict;
        cardForm.version = srv.version;
        byId("card-f-title").value = srv.title || "";
        byId("card-f-quantity").value = srv.quantity || "0";
        populateCardLinkOptions(srv.planId || "", srv.windowId || "");
        populateDualTime("card-exp", srv.expiresAt || "");
        byId("card-f-rules").value = srv.rules || "";
        byId("card-f-notes").value = srv.notes || "";
        cardForm.conflict = null;
        byId("card-conflict").hidden = true;
        setDlgBanner("card-form-banner", "已采用服务器最新版本。", "good");
    });
    byId("card-conflict-keep").addEventListener("click", () => {
        if (!cardForm.conflict) return;
        cardForm.version = cardForm.conflict.version;
        cardForm.conflict = null;
        byId("card-conflict").hidden = true;
        setDlgBanner("card-form-banner", "已保留你的草稿并更新版本号，确认后点击「保存修改」。", "info");
    });

    // Use Card Dialog wiring
    byId("use-dialog-close").addEventListener("click", () => useDlg.close());
    byId("use-form-cancel").addEventListener("click", () => useDlg.close());
    byId("use-form").addEventListener("submit", submitUseForm);
    byId("use-fill-now").addEventListener("click", () => fillServerNowInto("use-f-usedAt", "use-form-banner"));

    // Legacy Dialog wiring
    byId("legacy-dialog-close").addEventListener("click", () => legDlg.close());
    byId("legacy-form-cancel").addEventListener("click", () => legDlg.close());
    byId("legacy-form").addEventListener("submit", submitLegacyForm);
    byId("legacy-conflict-adopt").addEventListener("click", () => {
        if (!legForm.conflict) return;
        const srv = legForm.conflict;
        legForm.version = srv.version;
        byId("leg-f-title").value = srv.title || "";
        byId("leg-f-price").value = srv.price || "";
        byId("leg-f-currency").value = srv.currency || "";
        byId("leg-f-cycle").value = srv.cycle || "";
        byId("leg-f-renewalDate").value = srv.renewalDate || "";
        byId("leg-f-url").value = srv.url || "";
        byId("leg-f-notes").value = srv.notes || "";
        legForm.conflict = null;
        byId("legacy-conflict").hidden = true;
        setDlgBanner("legacy-form-banner", "已采用服务器最新版本。", "good");
    });
    byId("legacy-conflict-keep").addEventListener("click", () => {
        if (!legForm.conflict) return;
        legForm.version = legForm.conflict.version;
        legForm.conflict = null;
        byId("legacy-conflict").hidden = true;
        setDlgBanner("legacy-form-banner", "已保留草稿并更新版本号，确认后再次保存。", "info");
    });

    // State Conflict Dialog wiring
    byId("ai-sc-close").addEventListener("click", () => scDlg.close());
    byId("ai-sc-adopt").addEventListener("click", () => {
        scDlg.close();
        setBanner("已采用服务器当前状态。", "info");
    });
    byId("ai-sc-retry").addEventListener("click", async () => {
        if (!stateConflict) return;
        const {api, collection, action, serverItem} = stateConflict;
        scDlg.close();
        if (api === LEGACY_API) await toggleLegacyArchive(serverItem, action, null);
        else await toggleAiArchive(collection, serverItem, action, null);
    });

    document.addEventListener("visibilitychange", () => {
        if (!document.hidden) refresh();
    });
    window.setInterval(tickLiveCountdowns, 1000);
    window.setInterval(() => {
        if (!document.hidden && !submitting && !document.querySelector("dialog[open]")) {
            refresh();
        }
    }, 150_000);

    applyHashRoute();
    refresh();
})();
