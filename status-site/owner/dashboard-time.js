(() => {
    "use strict";

    const timeZone = "Asia/Shanghai";
    const datePattern = /^\d{4}-\d{2}-\d{2}$/;
    const instantPattern = /^(\d{4}-\d{2}-\d{2})[T ](?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})$/i;
    const fullSeconds = new Intl.DateTimeFormat("sv-SE", {
        timeZone, year: "numeric", month: "2-digit", day: "2-digit",
        hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23"
    });

    function calendarDate(value) {
        const text = typeof value === "string" ? value.trim() : "";
        if (!datePattern.test(text)) return "";
        const ms = Date.parse(text);
        return Number.isFinite(ms) && new Date(ms).toISOString().slice(0, 10) === text ? text : "";
    }

    function parseInstant(value) {
        if (typeof value !== "string") return NaN;
        const text = value.trim();
        const match = instantPattern.exec(text);
        if (!match || !calendarDate(match[1])) return NaN;
        return Date.parse(text.replace(" ", "T"));
    }

    function parseTimestamp(value) {
        if (typeof value !== "number") return parseInstant(value);
        // The dashboard's numeric feeds use Unix seconds or millisecond timestamps
        // in the current era. Strings must carry an explicit offset.
        const ms = value < 1e12 ? value * 1000 : value;
        return value > 0 && Math.abs(ms) <= 8.64e15 ? ms : NaN;
    }

    function full(ms, seconds = false) {
        if (!Number.isFinite(ms)) return "";
        const text = fullSeconds.format(ms);
        return seconds ? text : text.slice(0, -3);
    }

    function compact(ms, now = Date.now(), seconds = false) {
        if (!Number.isFinite(ms)) return "";
        const stamp = full(ms, seconds);
        const today = full(now).slice(0, 10);
        if (stamp.slice(0, 10) === today) return stamp.slice(11);
        return stamp.slice(0, 4) === today.slice(0, 4) ? stamp.slice(5) : stamp;
    }

    const futureToleranceMs = 90_000;
    const isFuture = (ms, now = Date.now()) => ms - now > futureToleranceMs;

    function startHeaderClock() {
        const clock = document.getElementById("beijing-clock");
        const line = document.getElementById("beijing-clock-line");
        let serverMs = NaN;
        let sampledAt = 0;
        function render() {
            const elapsed = performance.now() - sampledAt;
            if (Number.isFinite(serverMs) && elapsed < 180_000) {
                const utc = serverMs + elapsed;
                clock.dateTime = new Date(utc).toISOString();
                clock.textContent = new Date(utc + 8 * 3600_000).toISOString().slice(0, 19).replace("T", " ");
            } else {
                clock.removeAttribute("datetime");
                clock.textContent = "等待服务器校时";
            }
            line.hidden = false;
        }
        document.addEventListener("visibilitychange", () => {
            if (document.hidden) serverMs = NaN;
            else render();
        });
        render();
        window.setInterval(render, 1000);
        return (response, started) => {
            const header = response.headers.get("Date");
            const remote = header?.endsWith(" GMT") ? Date.parse(header) : NaN;
            const received = performance.now();
            const roundTrip = received - started;
            if (!Number.isFinite(remote) || Number(response.headers.get("Age")) > 0 || roundTrip > 5000) return;
            // HTTP Date has whole-second precision. Anchor subsequent ticks to elapsed time.
            serverMs = remote + 500 + roundTrip / 2;
            sampledAt = received;
            render();
        };
    }

    window.dashboardTime = Object.freeze({timeZone, calendarDate, parseInstant, parseTimestamp, full, compact, isFuture, startHeaderClock});
})();
