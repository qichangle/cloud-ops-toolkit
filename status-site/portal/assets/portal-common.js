(() => {
    "use strict";

    const SVG_NS = "http://www.w3.org/2000/svg";
    const BJ_OFFSET_MS = 8 * 3600_000;
    const CLOCK_MAX_AGE_MS = 180_000;

    const DECIMAL_RE = /^(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,6})?$/;
    const PRICE_RE = /^(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,4})?$/;
    const INTEGER_RE = /^(?:0|[1-9][0-9]{0,6})$/;
    const CURRENCY_RE = /^[A-Za-z]{3}$/;
    const CONTROL_RE = /[\u0000-\u001F\u007F-\u009F]/;
    const SECRET_RE = /(?:bearer|password|secret|token|api[_ -]?key)\s*[:=]\s*\S|-----BEGIN [^-]*PRIVATE KEY-----|\b(?:ya29\.|sk-(?:proj-)?[a-z0-9_-]{12,}|gh[pousr]_|github_pat_|xox[baprs]-|eyJ[A-Za-z0-9_-]+\.)/i;

    const PROVIDERS = [
        {id: "gpt", short: "GPT", label: "GPT / OpenAI", mark: "G"},
        {id: "claude", short: "Claude", label: "Claude / Anthropic", mark: "C"},
        {id: "gemini", short: "Gemini", label: "Gemini / Google", mark: "✦"}
    ];
    const PROVIDER_MAP = new Map(PROVIDERS.map(p => [p.id, p]));

    const UNITS = [
        {id: "percent", label: "百分比 (%)", suffix: "%"},
        {id: "requests", label: "请求次数", suffix: " 次"},
        {id: "messages", label: "消息条数", suffix: " 条"},
        {id: "tokens", label: "Tokens", suffix: " tokens"},
        {id: "credits", label: "额度点数", suffix: " 点"},
        {id: "other", label: "其他单位", suffix: ""}
    ];
    const UNIT_MAP = new Map(UNITS.map(u => [u.id, u]));

    const PERIODS = [
        {id: "", label: "未指定"},
        {id: "fixed", label: "定点周期"},
        {id: "rolling", label: "滚动窗口"},
        {id: "dynamic", label: "厂商动态"},
        {id: "custom", label: "自定义"}
    ];
    const PERIOD_MAP = new Map(PERIODS.map(p => [p.id, p.label]));

    const CYCLES = [
        {id: "", label: "未指定"},
        {id: "monthly", label: "月付"},
        {id: "yearly", label: "年付"},
        {id: "quarterly", label: "季付"},
        {id: "weekly", label: "周付"},
        {id: "one_time", label: "一次性"},
        {id: "other", label: "其他"}
    ];
    const CYCLE_MAP = new Map(CYCLES.map(c => [c.id, c.label]));

    const ERROR_MESSAGES = new Map([
        ["viewer_required", "登录会话不可用，请重新验证后刷新页面。"],
        ["paired_same_origin_required", "当前会话仅支持只读，请使用已配对的同源设备编辑。"],
        ["version_conflict", "服务器上的记录已更新，请核对后再决定保留或采用。"],
        ["request_id_conflict", "提交标识与已有记录冲突，请刷新后重试。"],
        ["entry_limit", "记录数量已达上限（500 条）。"],
        ["item_not_found", "该记录不存在或已移除，请刷新列表。"],
        ["title_required", "请填写标题。"],
        ["provider_and_alias_required", "请选择供应商并填写账号/套餐别名。"],
        ["plan_title_and_unit_required", "请选择所属套餐并填写窗口名称与单位。"],
        ["card_title_and_quantity_required", "请填写重置卡名称和有效总数量（非负整数）。"],
        ["invalid_url", "链接须以 https:// 开头，不含 ?、#、空格或敏感凭据。"],
        ["invalid_price", "金额格式无效，请填写非负数字（最多 4 位小数）或留空。"],
        ["invalid_currency", "币种须为 3 位字母（如 USD、CNY）或留空。"],
        ["invalid_cycle", "所选账期不在允许范围内。"],
        ["invalid_renewal_date", "续费日期须为有效的 YYYY-MM-DD 日期或留空。"],
        ["invalid_quantity", "额度数值须为非负数字（最多 6 位小数）或留空。"],
        ["invalid_percent", "百分比单位的数值不能超过 100。"],
        ["invalid_period", "周期类型不在允许范围内。"],
        ["invalid_interval_minutes", "周期分钟数须为 1 至 525600 的整数，或留空。"],
        ["invalid_timestamp", "时间格式无效，请重新选择有效的北京时间。"],
        ["invalid_use_timestamp", "使用时间须为有效的北京时间且不能晚于当前服务器时间。"],
        ["invalid_link", "关联的套餐或窗口标识无效。"],
        ["linked_item_unavailable", "关联的套餐或窗口不存在或已归档，请刷新核对。"],
        ["window_plan_is_fixed", "已有窗口不能修改所属套餐。"],
        ["window_plan_mismatch", "所选窗口不属于当前选择的套餐。"],
        ["quantity_below_recorded_uses", "总数量不能小于已记录的使用次数。"],
        ["card_archived", "该重置卡已归档，恢复后方可记录使用。"],
        ["no_cards_remaining", "该重置卡剩余数量为 0，无法继续扣减。"],
        ["card_expired_at_use", "所选使用时间已达到或晚于重置卡到期时间。"],
        ["invalid_item", "填写内容包含不支持的字符、超出长度或疑似包含凭据/卡密。"],
        ["invalid_version", "记录版本号无效，请刷新页面。"],
        ["invalid_action", "操作类型不受支持。"],
        ["invalid_collection", "集合类型不受支持。"],
        ["invalid_request", "请求参数格式有误，请刷新后重试。"],
        ["invalid_json", "请求内容无法解析。"],
        ["body_too_large", "提交内容超出大小限制。"],
        ["json_required", "请求格式必须为 JSON。"],
        ["rate_limited", "操作过于频繁，请稍后重试。"],
        ["storage_unavailable", "服务器存储暂不可用，请稍后重试。"]
    ]);

    const dt = window.dashboardTime;
    let headerSync = null;
    let clockServerMs = NaN;
    let clockPerfAt = 0;

    function initClock() {
        if (!headerSync && dt && typeof dt.startHeaderClock === "function"
            && document.getElementById("beijing-clock") && document.getElementById("beijing-clock-line")) {
            headerSync = dt.startHeaderClock();
        }
        document.addEventListener("visibilitychange", () => {
            if (document.hidden) clockServerMs = NaN;
        });
    }

    function syncClockFromResponse(response, startedPerf, serverNowIso) {
        if (headerSync && response) {
            headerSync(response, startedPerf);
        }
        const received = performance.now();
        const rtt = received - startedPerf;
        if (rtt > 5000) return;

        if (typeof serverNowIso === "string" && serverNowIso) {
            const parsed = dt ? dt.parseInstant(serverNowIso) : Date.parse(serverNowIso);
            if (Number.isFinite(parsed)) {
                clockServerMs = parsed + rtt / 2;
                clockPerfAt = received;
                return;
            }
        }
        if (response) {
            const header = response.headers.get("Date");
            const age = Number(response.headers.get("Age"));
            const remote = header && header.endsWith(" GMT") ? Date.parse(header) : NaN;
            if (Number.isFinite(remote) && !(age > 0)) {
                clockServerMs = remote + 500 + rtt / 2;
                clockPerfAt = received;
            }
        }
    }

    function getServerNowMs() {
        if (!Number.isFinite(clockServerMs)) return NaN;
        const elapsed = performance.now() - clockPerfAt;
        if (elapsed < 0 || elapsed >= CLOCK_MAX_AGE_MS) return NaN;
        return clockServerMs + elapsed;
    }

    function el(tag, className, text) {
        const node = document.createElement(tag);
        if (className) node.className = className;
        if (text !== undefined && text !== null) node.textContent = String(text);
        return node;
    }

    function svgEl(tag, attrs) {
        const node = document.createElementNS(SVG_NS, tag);
        if (attrs) {
            for (const [key, val] of Object.entries(attrs)) {
                if (val !== undefined && val !== null) node.setAttribute(key, String(val));
            }
        }
        return node;
    }

    function createMeter(percent) {
        const clamped = Number.isFinite(percent) ? Math.max(0, Math.min(100, percent)) : 0;
        const svg = svgEl("svg", {
            class: "p-meter",
            viewBox: "0 0 100 6",
            preserveAspectRatio: "none",
            "aria-hidden": "true"
        });
        svg.append(
            svgEl("rect", {class: "p-meter-track", x: "0", y: "0", width: "100", height: "6", rx: "3"}),
            svgEl("rect", {class: "p-meter-fill", x: "0", y: "0", width: clamped.toFixed(2), height: "6", rx: "3"})
        );
        return svg;
    }

    function makeUuid() {
        if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
            return crypto.randomUUID().toLowerCase();
        }
        const bytes = new Uint8Array(16);
        crypto.getRandomValues(bytes);
        bytes[6] = (bytes[6] & 0x0f) | 0x40;
        bytes[8] = (bytes[8] & 0x3f) | 0x80;
        const hex = Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("");
        return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join("-");
    }

    function normalizeSingleLine(value) {
        if (typeof value !== "string") return "";
        return value.replace(/[\r\n\t]+/g, " ").trim();
    }

    function hasControlChars(value) {
        return typeof value === "string" && CONTROL_RE.test(value);
    }

    function hasSecretPattern(value) {
        return typeof value === "string" && SECRET_RE.test(value);
    }

    function isValidHttpsUrl(value) {
        if (typeof value !== "string" || !value || value.length > 500) return false;
        if (!value.startsWith("https://") || value.includes("?") || value.includes("#") || /\s/.test(value)) {
            return false;
        }
        try {
            const decoded = decodeURIComponent(value);
            if (CONTROL_RE.test(decoded) || decoded.includes("\\") || SECRET_RE.test(decoded)) {
                return false;
            }
            const parsed = new URL(value);
            if (parsed.protocol !== "https:" || !parsed.hostname) return false;
            if (parsed.username || parsed.password || value.slice(8).split("/")[0].includes("%")) return false;
            return true;
        } catch {
            return false;
        }
    }

    function formatUrlHost(value) {
        if (!isValidHttpsUrl(value)) return "";
        try {
            return new URL(value).hostname;
        } catch {
            return "";
        }
    }

    function isValidDecimal(value) {
        return typeof value === "string" && value.length <= 24 && DECIMAL_RE.test(value);
    }

    function isValidPrice(value) {
        return typeof value === "string" && value.length <= 18 && PRICE_RE.test(value);
    }

    function isValidInteger(value) {
        return typeof value === "string" && value.length <= 7 && INTEGER_RE.test(value);
    }

    function isValidCurrency(value) {
        return typeof value === "string" && CURRENCY_RE.test(value);
    }

    function isValidDateOnly(value) {
        if (typeof value !== "string" || !value) return false;
        return Boolean(dt && dt.calendarDate(value));
    }

    function parseInstant(value) {
        if (typeof value !== "string" || !value) return NaN;
        return dt ? dt.parseInstant(value) : NaN;
    }

    function formatBeijingFull(value, seconds = false) {
        const ms = typeof value === "number" ? value : parseInstant(value);
        if (!Number.isFinite(ms)) return "";
        const iso = new Date(ms + BJ_OFFSET_MS).toISOString();
        return iso.slice(0, seconds ? 19 : 16).replace("T", " ");
    }

    function formatBeijingInputValue(value, withSeconds = false) {
        const ms = typeof value === "number" ? value : parseInstant(value);
        if (!Number.isFinite(ms)) return "";
        const iso = new Date(ms + BJ_OFFSET_MS).toISOString();
        return iso.slice(0, withSeconds ? 19 : 16);
    }

    function parseBeijingInputToIso(raw) {
        if (typeof raw !== "string") return "";
        const text = raw.trim();
        if (!text) return "";
        const match = /^(\d{4}-\d{2}-\d{2})T(\d{2}:\d{2})(?::(\d{2}))?$/.exec(text);
        if (!match) return "";
        if (!isValidDateOnly(match[1])) return "";
        const sec = match[3] || "00";
        const iso = `${match[1]}T${match[2]}:${sec}+08:00`;
        return Number.isFinite(parseInstant(iso)) ? iso : "";
    }

    function formatDuration(ms) {
        if (!Number.isFinite(ms) || ms < 0) return "";
        const totalSec = Math.floor(ms / 1000);
        if (totalSec < 60) return `${Math.max(1, totalSec)} 秒`;
        const totalMin = Math.floor(totalSec / 60);
        const sec = totalSec % 60;
        if (totalMin < 60) return sec > 0 && totalMin < 10 ? `${totalMin} 分 ${sec} 秒` : `${totalMin} 分钟`;
        const totalHours = Math.floor(totalMin / 60);
        const min = totalMin % 60;
        if (totalHours < 24) return min > 0 ? `${totalHours} 小时 ${min} 分` : `${totalHours} 小时`;
        const days = Math.floor(totalHours / 24);
        const hours = totalHours % 24;
        return hours > 0 ? `${days} 天 ${hours} 小时` : `${days} 天`;
    }

    function getServerBeijingDate() {
        const nowMs = getServerNowMs();
        if (!Number.isFinite(nowMs)) return "";
        return new Date(nowMs + BJ_OFFSET_MS).toISOString().slice(0, 10);
    }

    function describeExpiry(rawValue, labelPrefix) {
        if (!rawValue) return null;
        if (isValidDateOnly(rawValue)) {
            const today = getServerBeijingDate();
            let tone = "neutral";
            let suffix = "（仅日期）";
            if (today) {
                if (rawValue < today) {
                    tone = "bad";
                    suffix = "（已过日期）";
                } else if (rawValue === today) {
                    tone = "warn";
                    suffix = "（今日到期）";
                }
            }
            return {text: `${labelPrefix} ${rawValue}${suffix}`, tone};
        }
        const ms = parseInstant(rawValue);
        if (!Number.isFinite(ms)) return {text: `${labelPrefix} 时间待核`, tone: "unknown"};
        const stamp = formatBeijingFull(ms, false) + " 北京时间";
        const nowMs = getServerNowMs();
        if (!Number.isFinite(nowMs)) {
            return {text: `${labelPrefix} ${stamp}`, tone: "neutral"};
        }
        const diff = ms - nowMs;
        if (diff <= 0) {
            return {text: `${labelPrefix} 已到期（${stamp}）`, tone: "bad"};
        }
        const tone = diff <= 7 * 86400_000 ? "warn" : "neutral";
        return {text: `${labelPrefix} ${stamp}（剩 ${formatDuration(diff)}）`, tone};
    }

    function formatQuantity(value, unitId) {
        if (value === undefined || value === null || value === "") return "";
        const unit = UNIT_MAP.get(unitId);
        const suffix = unit ? unit.suffix : "";
        return String(value) + suffix;
    }

    function errorMessage(code, status) {
        if (code && ERROR_MESSAGES.has(code)) return ERROR_MESSAGES.get(code);
        if (status === 401) return "登录会话已失效，请重新验证后刷新页面。";
        if (status === 403) return "当前会话仅支持只读，请使用已配对的同源设备操作。";
        if (status === 404) return "请求的资源不存在。";
        if (status === 409) return "数据状态冲突，请刷新后重试。";
        if (status === 429) return "请求过于频繁，请稍后重试。";
        if (status >= 500) return "服务器暂不可用，请稍后重试。";
        return "请求未能完成，请稍后重试。";
    }

    async function apiGet(url) {
        const started = performance.now();
        try {
            const response = await fetch(url, {
                method: "GET",
                credentials: "same-origin",
                cache: "no-store",
                signal: AbortSignal.timeout(12_000)
            });
            let data = null;
            try {
                data = await response.json();
            } catch {
                data = null;
            }
            syncClockFromResponse(response, started, data && data.serverNow);
            if (!response.ok) {
                return {
                    ok: false,
                    status: response.status,
                    error: data && data.error ? data.error : "",
                    message: errorMessage(data && data.error, response.status),
                    data
                };
            }
            return {ok: true, status: response.status, data};
        } catch {
            return {ok: false, status: 0, error: "network_error", message: "网络读取失败，请点击刷新重试。", data: null};
        }
    }

    async function apiPost(url, payload) {
        const started = performance.now();
        try {
            const response = await fetch(url, {
                method: "POST",
                credentials: "same-origin",
                cache: "no-store",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify(payload),
                signal: AbortSignal.timeout(12_000)
            });
            let data = null;
            try {
                data = await response.json();
            } catch {
                data = null;
            }
            syncClockFromResponse(response, started, data && data.serverNow);
            if (!response.ok) {
                return {
                    ok: false,
                    status: response.status,
                    error: data && data.error ? data.error : "",
                    message: errorMessage(data && data.error, response.status),
                    data
                };
            }
            return {ok: true, status: response.status, data};
        } catch {
            return {ok: false, status: 0, error: "network_error", message: "网络连接失败，可重试提交。", data: null};
        }
    }

    function parseScaledDecimal(text, scale) {
        if (typeof text !== "string" || !text) return null;
        const parts = text.split(".");
        const whole = parts[0] || "0";
        const frac = (parts[1] || "").padEnd(scale, "0").slice(0, scale);
        try {
            return BigInt(whole) * (10n ** BigInt(scale)) + BigInt(frac);
        } catch {
            return null;
        }
    }

    function formatScaledDecimal(bigVal, scale) {
        const factor = 10n ** BigInt(scale);
        const whole = bigVal / factor;
        const frac = (bigVal % factor).toString().padStart(scale, "0").replace(/0+$/, "");
        return frac ? `${whole}.${frac}` : `${whole}`;
    }

    function bindDialogAccessibility(dialog, onClose) {
        let opener = null;
        dialog.addEventListener("close", () => {
            if (typeof onClose === "function") onClose();
            if (opener && typeof opener.focus === "function" && document.contains(opener)) {
                opener.focus();
            }
            opener = null;
        });
        dialog.addEventListener("click", event => {
            if (event.target === dialog) dialog.close();
        });
        return {
            open(triggerEl) {
                opener = triggerEl || document.activeElement;
                if (!dialog.open) dialog.showModal();
            },
            close() {
                if (dialog.open) dialog.close();
            }
        };
    }

    window.portalCommon = Object.freeze({
        PROVIDERS,
        PROVIDER_MAP,
        UNITS,
        UNIT_MAP,
        PERIODS,
        PERIOD_MAP,
        CYCLES,
        CYCLE_MAP,
        initClock,
        syncClockFromResponse,
        getServerNowMs,
        getServerBeijingDate,
        el,
        svgEl,
        createMeter,
        makeUuid,
        normalizeSingleLine,
        hasControlChars,
        hasSecretPattern,
        isValidHttpsUrl,
        formatUrlHost,
        isValidDecimal,
        isValidPrice,
        isValidInteger,
        isValidCurrency,
        isValidDateOnly,
        parseInstant,
        formatBeijingFull,
        formatBeijingInputValue,
        parseBeijingInputToIso,
        formatDuration,
        describeExpiry,
        formatQuantity,
        errorMessage,
        apiGet,
        apiPost,
        parseScaledDecimal,
        formatScaledDecimal,
        bindDialogAccessibility
    });
})();
