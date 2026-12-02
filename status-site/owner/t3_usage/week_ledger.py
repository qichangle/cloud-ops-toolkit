"""Join local metering evidence to observed subscription windows.

Native identifiers and paths live only in process memory. The persisted history
contains the same account/pool aliases and quota readings as the private DTO.
"""

import base64
from bisect import bisect_left
from collections import Counter, defaultdict
from contextlib import closing, suppress
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tempfile


WEEK = 604800
HISTORY = 28 * 86400
WINDOW_SLOP = 300
RESET_CLOCK_SLOP = 90
MAX_POINTS = 36
MODEL = re.compile(r"(?:gpt|claude|codex|o[134])[a-z0-9_.-]{0,79}")
UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
PRICE_KEYS = ("input_cost_per_token", "cache_read_input_token_cost", "cache_creation_input_token_cost",
              "cache_creation_input_token_cost_above_1hr", "output_cost_per_token")


def utc(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def epoch(value):
    if isinstance(value, str):
        with suppress(ValueError, OverflowError, OSError):
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo:
                return parsed.timestamp()
    return None


def json_file(path):
    try:
        return json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}


def keypath(path):
    return os.path.normcase(os.path.realpath(str(path)))


def readonly(path):
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.execute("PRAGMA query_only=ON")
    return conn


def native_bindings(db):
    bindings = defaultdict(set)
    with suppress(sqlite3.Error), closing(readonly(db)) as conn:
        for instance, raw in conn.execute("""
            SELECT provider_instance_id, payload_json
              FROM orchestration_v2_projection_provider_threads
             WHERE provider_instance_id IS NOT NULL
        """):
            with suppress(ValueError, AttributeError):
                ref = json.loads(raw).get("nativeThreadRef") or {}
                sid = ref.get("nativeId")
                if isinstance(sid, str) and UUID.fullmatch(sid):
                    bindings[sid].add(instance)
    return bindings


def account_roots(settings, reports, aliases):
    """Require the configured home and the live provider identity to agree."""
    roots, by_instance = {}, {}
    for report in reports:
        if report["origin"] != "windows" or report.get("identity_scope") == "hub" or not report["enabled"]:
            continue
        instance, driver = report["instance"], report["driver"]
        if driver not in ("codex", "claudeAgent"):
            continue
        config = settings.get("providerInstances", {}).get(instance, {}).get("config", {})
        home = config.get("homePath")
        email = report["auth"].get("email")
        if not home or not isinstance(email, str) or not email:
            continue
        root, current_account = Path(home), None
        if driver == "claudeAgent":
            oauth = json_file(root / ".claude.json").get("oauthAccount") or {}
            reported_email = oauth.get("emailAddress")
            folders = ["projects"]
        else:
            tokens = json_file(root / "auth.json").get("tokens") or {}
            try:
                jwt = tokens["id_token"].split(".")[1]
                claims = json.loads(base64.urlsafe_b64decode(jwt + "=" * (-len(jwt) % 4)))
                reported_email = claims.get("email")
                openai = claims.get("https://api.openai.com/auth") or {}
                current_account = openai.get("chatgpt_account_id")
                if not current_account or tokens.get("account_id") != current_account:
                    continue
            except (KeyError, IndexError, ValueError, TypeError):
                continue
            folders = ["sessions", "archived_sessions"]
        if not isinstance(reported_email, str) or reported_email.casefold().strip() != email.casefold().strip():
            continue
        account = aliases.get(instance)
        if not account:
            continue
        by_instance[instance] = account
        for folder in folders:
            location = keypath(root / folder)
            evidence = (account, current_account)
            if location not in roots:
                roots[location] = evidence
            elif roots[location] != evidence:
                roots[location] = None
    return roots, by_instance


def file_account(path, roots):
    location = keypath(path)
    for root, evidence in roots.items():
        if location.startswith(root + os.sep):
            return evidence
    return None


def window_readings(payload, at):
    limits = payload.get("rate_limits")
    if not isinstance(limits, dict) or limits.get("limit_id") != "codex":
        return
    for field in ("primary", "secondary"):
        window = limits.get(field)
        if not isinstance(window, dict) or window.get("window_minutes") != WEEK // 60:
            continue
        reset, used = window.get("resets_at"), window.get("used_percent")
        if (type(reset) is int and type(used) in (int, float) and 0 <= used <= 100
                and reset - WEEK <= at < reset):
            yield at, reset, used


def codex_log(path, since, zstd):
    """Read only account metadata and quota events, including compressed rollouts."""
    marker = (b'"type":"session_meta"', b'"type": "session_meta"',
              b'"type":"token_count"', b'"type": "token_count"')
    owner, observations = None, {}
    process = None
    try:
        if path.suffix == ".zst":
            if not zstd:
                return None, []
            process = subprocess.Popen([zstd, "-q", "-dc", "--", str(path)], stdout=subprocess.PIPE,
                                       stderr=subprocess.DEVNULL,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            stream = process.stdout
        else:
            stream = path.open("rb")
        with stream:
            for line in stream:
                if not any(needle in line for needle in marker):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                payload = row.get("payload") or {}
                if row.get("type") == "session_meta" and owner is None:
                    owner = payload.get("creator_account_id")
                if row.get("type") != "event_msg" or payload.get("type") != "token_count":
                    continue
                at = epoch(row.get("timestamp"))
                if at is not None and at >= since:
                    for reading in window_readings(payload, at):
                        observations[reading] = None
        if process and process.wait() != 0:
            return None, []
    except OSError:
        return None, []
    finally:
        if process and process.poll() is None:
            process.kill()
            process.wait()
    return owner, sorted(observations)


def native_window(at, readings, stamps):
    """Prefer a same-file rate-limit epoch; avoid guessing across resets."""
    i = bisect_left(stamps, at)
    close = [row for row in readings[max(i - 1, 0):i + 1]
             if abs(row[0] - at) <= WINDOW_SLOP and row[1] - WEEK <= at < row[1]]
    if not close:
        return None
    exact = [item for item in close if item[0] == at]
    candidates = exact or close
    resets = [item[1] for item in candidates]
    if max(resets) - min(resets) > RESET_CLOCK_SLOP:
        return None
    return min(candidates, key=lambda item: abs(item[0] - at))[1]


def finite_decimal(value):
    if type(value) not in (int, float, str, Decimal):
        return None
    with suppress(InvalidOperation, ValueError):
        d = Decimal(str(value))
        if d.is_finite() and 0 <= d < 10**16:
            return d
    return None


def usd(value):
    return format(round(value, 12).normalize(), "f") if value is not None else None


def rate_component(entry, key, suffix):
    return finite_decimal(entry.get(key + suffix))


def cost_at_rates(table, model, speed, tokens, write_1h, at):
    entry = table.get(model)
    if not isinstance(entry, dict):
        return None
    tier = max((int(match[1]) for key in entry
                for match in [re.fullmatch(r"input_cost_per_token_above_(\d{1,7})k_tokens(?:_priority|_ultrafast)?", key)]
                if match and sum(tokens[:3]) > int(match[1]) * 1000), default=0)
    long_key = f"_above_{tier}k_tokens" if tier else ""
    base = [rate_component(entry, k, long_key) for k in PRICE_KEYS]
    base = [x if x is not None else rate_component(entry, k, "") for x, k in zip(base, PRICE_KEYS)]
    if model.startswith("claude-") and base[0] is not None:
        if base[2] is None:
            base[2] = base[0] * Decimal("1.25")
        if base[3] is None:
            base[3] = base[0] * 2
    if speed:
        factor = None
        if speed == 2 and model in ("gpt-6.2-sol", "gpt-6.2-astra"):
            # OpenAI's promotional rate applies to long context as well.
            promo_end = datetime(2027, 3, 1, 8, tzinfo=timezone.utc).timestamp()
            factor = 3 if at < promo_end else 6
        elif speed == 1:
            factor = finite_decimal((entry.get("provider_specific_entry") or {}).get("fast"))
        if factor:
            base = [x * factor if x is not None else None for x in base]
        else:
            speed_suffix = "_priority" if speed == 1 else "_ultrafast"
            suffix = long_key + speed_suffix
            if rate_component(entry, PRICE_KEYS[0], suffix) is None:
                if long_key:
                    return None
                suffix = speed_suffix
            accelerated = [rate_component(entry, k, suffix) for k in PRICE_KEYS]
            if accelerated[0] is None or accelerated[-1] is None:
                return None
            if base[0]:
                ratio = accelerated[0] / base[0]
                accelerated = [x if x is not None else y * ratio if y is not None else None
                               for x, y in zip(accelerated, base)]
            base = accelerated
    inp, read, write, output = tokens
    amounts = (inp, read, write - write_1h, write_1h, output)
    if any(n and r is None for n, r in zip(amounts, base)):
        return None
    return sum((n * r for n, r in zip(amounts, base) if n), Decimal(0))


def cc_token_key(fields):
    inp, out, read, write, semantics = fields[:5]
    if any(type(n) is not int or n < 0 for n in fields[:4]) or semantics not in (0, 1, 2):
        return None
    inp -= (read, read + write, 0)[semantics]
    return (inp, read, write, out) if inp >= 0 else None


def cc_index(db, since, through):
    """Only allowlisted metering columns, no request or response bodies."""
    wanted_fields = """
        input_tokens, output_tokens, cache_read_tokens, cache_creation_tokens, input_token_semantics,
        input_cost_usd, output_cost_usd, cache_read_cost_usd, cache_creation_cost_usd, total_cost_usd
    """
    rows = defaultdict(list)
    with suppress(sqlite3.Error), closing(readonly(db)) as conn:
        for app, sid, rid, provider, at, model, rate, multiplier, *fields in conn.execute(f"""
            SELECT app_type,session_id,request_id,provider_id,created_at,model,pricing_model,cost_multiplier,
                   {wanted_fields}
              FROM proxy_request_logs
             WHERE created_at >= ? AND created_at < ? AND status_code=200
               AND ((app_type='codex' AND data_source='codex_session')
                 OR (app_type='claude' AND data_source='session_log'))
        """, (int(since), int(through) + 1)):
            if not sid or not rid or not provider or type(at) is not int:
                continue
            # Claude log input is already exclusive of cache categories.
            tokens = cc_token_key(fields if app == "codex" else [*fields[:4], 2])
            if tokens is None:
                continue
            values = tuple(map(finite_decimal, fields[5:]))
            recorded = values[-1]
            if (None in values or sum(values[:-1]) != recorded or not recorded
                    or not finite_decimal(multiplier)):
                recorded = None
            rows[app, sid, at, model, tokens].append((rate, recorded))
    return rows


def event_key(app, row):
    return app, row[8] or (row[2], row[0], row[1], tuple(row[3:7]), row[10])


def ledger(home, roots, by_instance, since, through):
    with (home / "usage-scan-cache-v17.json").open("rb") as stream:
        cache = json.load(stream)
        cache_cutoff = os.fstat(stream.fileno()).st_mtime
    rates = json_file(home / "usage-model-rates.json")
    table = rates.get("document", {})
    if cache.get("version") != 17 or not table:
        raise ValueError("missing compatible T3 metering cache")
    bindings = native_bindings(home / "statev2.sqlite")
    cc = cc_index(Path.home() / ".cc-switch/cc-switch.db", since, through)
    models, sessions = cache["models"], cache["sessions"]
    all_records, quota = {}, defaultdict(set)
    unmatched = defaultdict(dict)
    zstd = shutil.which("zstd.exe")
    for locator, file in cache["files"].items():
        app = file["p"]
        if app not in ("codex", "claude"):
            continue
        recent = [r for r in file["r"] + file["t"] if since <= r[0] / 1000 <= through]
        if not recent:
            continue
        path = Path(locator)
        root = file_account(path, roots)
        if root is None:
            continue
        account, expected = root
        readings, stamps = [], []
        if app == "codex":
            owner, readings = codex_log(path, since, zstd)
            if not expected or owner != expected:
                unmatched[account].update((event_key(app, r), r[0] / 1000) for r in recent)
                continue
            readings = [reading for reading in readings if reading[0] <= through]
            stamps = [r[0] for r in readings]
            quota[account].update(readings)
        for r in recent:
            at, model, session = r[0] / 1000, models[r[1]], sessions[r[2]]
            key = event_key(app, r)
            if not MODEL.fullmatch(model):
                continue
            # An explicitly different registered instance trumps directory coincidence.
            owners = bindings.get(session, set())
            if owners and any(by_instance.get(i) != account for i in owners):
                unmatched[account][key] = at
                continue
            tokens = tuple(r[3:7])
            ttl = r[13] if len(r) > 13 else 0
            if any(type(n) is not int or n < 0 for n in tokens) or not 0 <= ttl <= tokens[2]:
                continue
            # Prefer per-event evidence, then fallback to a nearby reading of the same native file.
            reset = native_window(at, readings, stamps) if app == "codex" else None
            if app == "codex" and reset is None:
                unmatched[account][key] = at
                continue
            cc_key = app, session, int(at), model, tokens
            candidates = cc.get(cc_key, [])
            cc_match = len(candidates) == 1
            rate, recorded = candidates[0] if cc_match else (None, None)
            priced_model = models[r[11]] if r[11] is not None else model
            value = cost_at_rates(table, priced_model, r[10], tokens, ttl, at)
            fallback = value
            source = ("official_ultrafast" if r[10] == 2 and priced_model in ("gpt-6.2-sol", "gpt-6.2-astra")
                      else "table")
            fallback_source = source
            # Keep applied CC fast-tier evidence when available, while an unmarked
            # standard CC row cannot override T3's observed fast/ultrafast rate.
            if (app == "codex" and recorded is not None and isinstance(rate, str)
                    and "-ultrafast-requested-" in rate and (r[10] == 0 or value is None)):
                value, source = recorded, "cc_tier"
            elif value is None and recorded is not None and r[10] == 0 and app == "codex":
                value, source = recorded, "cc_ledger"
            record = (account, at, reset, model, value, cc_key if cc_match else None, source, fallback,
                      fallback_source)
            previous = all_records.get(key)
            if key not in all_records:
                all_records[key] = record
            elif previous and (previous[0] != account or previous[3] != model
                               or (reset is not None and abs(previous[2] - reset) > RESET_CLOCK_SLOP)):
                unmatched[previous[0]][key] = previous[1]
                unmatched[account][key] = at
                all_records[key] = None
            elif previous and (previous[4] is None or record[5] and not previous[5]):
                all_records[key] = record
    for key, item in all_records.items():
        if item and item[0] in unmatched:
            unmatched[item[0]].pop(key, None)
    gaps = {account: tuple(by_key.values()) for account, by_key in unmatched.items()}
    fetched_at = rates.get("fetchedAtMs")
    pricing_at = utc(fetched_at / 1000) if isinstance(fetched_at, int) else None
    return unique_events(all_records.values()), quota, gaps, pricing_at, cache_cutoff


def unique_events(records):
    events = defaultdict(list)
    unique = [record for record in records if record is not None]
    cc_counts = Counter(row[5] for row in unique if row[5] is not None)
    for account, at, reset, model, value, cc_key, source, fallback, fallback_source in unique:
        matched = cc_counts.get(cc_key) == 1
        events[account].append((at, reset, model, value if matched else fallback, matched,
                                source if matched else fallback_source))
    for items in events.values():
        items.sort(key=lambda row: row[0])
    return events


def thin(readings, limit=MAX_POINTS):
    if len(readings) <= limit:
        return readings
    # Keep real first/last readings and sample the intervening timeline.
    indexes = {round(i * (len(readings) - 1) / (limit - 1)) for i in range(limit)}
    return [reading for index, reading in enumerate(readings) if index in indexes]


def trend_points(values):
    if len(values) <= MAX_POINTS:
        return values
    latest = set()
    for fields in (("valuedUsd",), ("usedPercent",), ("valuedUsd", "usedPercent")):
        point = next((p for p in reversed(values) if all(p[field] is not None for field in fields)), None)
        if point is not None:
            latest.add(point["at"])
    selected = {p["at"] for p in thin(values, limit=MAX_POINTS - len(latest))} | latest
    return [p for p in values if p["at"] in selected]


def read_prior(path, since):
    data = json_file(path)
    rows = data.get("series") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return {}
    prior = {}
    for row in rows[:30]:
        if (isinstance(row, dict) and isinstance(row.get("id"), str)
                and re.fullmatch("[0-9a-f]{20}", row["id"])
                and (epoch(row.get("windowEndAt")) or 0) > since
                and row.get("windowSource") == "t3_provider_limits"):
            prior[row["id"]] = row
    return prior


def save_prior(path, series):
    """An atomic bounded cache of redacted quota observations only."""
    fields = ("id", "provider", "product", "accountAlias", "poolId", "rangeKind", "windowStartAt",
              "windowEndAt", "valuedFromAt", "windowSource", "modelScope", "linkedPoolId", "origin", "closedAt")
    output = []
    for row in series:
        if row["windowSource"] != "t3_provider_limits":
            continue
        item = {k: row[k] for k in fields if k in row}
        item["observations"] = [{"id": reading["id"], "at": reading["at"], "usedPercent": reading["usedPercent"]}
                                for reading in row["observations"] if reading["usedPercent"] is not None]
        output.append(item)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            json.dump({"series": output[:30]}, stream, ensure_ascii=True, allow_nan=False)
            stream.flush()
            stream.close()
            os.replace(str(pending), str(path))
        finally:
            with suppress(FileNotFoundError):
                pending.unlink()


def reset_clusters(resets):
    """Collapse small clock drift within one reset, with a fixed-width bound."""
    clusters = []
    for reset in sorted(set(resets)):
        if clusters and reset - clusters[-1][0] <= RESET_CLOCK_SLOP:
            clusters[-1].append(reset)
        else:
            clusters.append([reset])
    return clusters


def history_rows(series, quota, prior, alias):
    merged = dict(prior)
    current = {}
    for row in series:
        key = row["id"]
        old_points = prior.get(key, {}).get("observations", [])
        if row["product"] == "codex":
            reset = epoch(row["windowEndAt"])
            previous = next((other for other in prior.values()
                             if other["accountAlias"] == row["accountAlias"] and other["poolId"] == row["poolId"]
                             and abs(epoch(other["windowEndAt"]) - reset) <= RESET_CLOCK_SLOP), None)
            if previous is not None:
                key = previous["id"]
                old_points = previous["observations"]
                row = {**row, "id": key}
        merged[key] = {**row, "observations": old_points + row["observations"]}
        if row["product"] == "codex" and row.get("origin") == "windows":
            current[row["accountAlias"]] = row
    for account, readings in quota.items():
        live = current.get(account)
        if live is None:
            continue
        end_rows = defaultdict(list)
        for at, end, used in sorted(readings):
            end_rows[end].append((at, used))
        live_reset = epoch(live["windowEndAt"])
        for cluster in reset_clusters([*end_rows, live_reset]):
            end = live_reset if live_reset in cluster else max(cluster, key=lambda r: len(end_rows[r]))
            points = sorted(point for reset in cluster for point in end_rows[reset])
            if not points:
                continue
            reset = utc(end)
            key = live["id"] if reset == live["windowEndAt"] else alias(live["poolId"], reset, "codex-week")
            # Multiple traces can carry the same stale reading. Keep anchors at
            # each actual percentage change and the final observation.
            anchors, used_before = [], None
            for point in points:
                if used_before is None or point[1] > used_before:
                    anchors.append(point)
                    used_before = point[1]
            # Concurrent sessions can replay stale cached percentages. Keep the
            # latest reading at the high-water mark for this same reset epoch.
            anchors.append(next(point for point in reversed(points) if point[1] == used_before))
            row = merged.get(key) or {
                **live, "id": key, "windowStartAt": utc(end - WEEK), "windowEndAt": reset,
                "valuedFromAt": utc(end - WEEK), "observations": [],
            }
            merged[key] = {**row, "_resetMembers": cluster,
                           "windowSource": "codex_native_rate_limits" if key != live["id"] else row["windowSource"],
                           "observations": row["observations"] + [
                {"id": alias(key, utc(at)), "at": utc(at), "usedPercent": used}
                for at, used in thin(anchors)]}
    return list(merged.values())


def in_pool(model, scope):
    if not scope:
        return True
    if scope in ("sonnet", "opus", "fable", "haiku"):
        return model.startswith("claude-" + scope + "-")
    return model in scope if isinstance(scope, list) else False


def value_observations(row, records, gaps, cutoff, alias):
    start, end = epoch(row["windowStartAt"]), epoch(row["windowEndAt"])
    if start is None or end is None:
        return
    closed = epoch(row.get("closedAt"))
    stops_at = min(end, closed) if closed is not None else end
    points = {}
    for reading in row["observations"]:
        at = epoch(reading.get("at"))
        used = finite_decimal(reading.get("usedPercent"))
        if at is not None and start <= at < stops_at and used is not None and used <= 100:
            if at in points and points[at] != used:
                points[at] = None
            else:
                points[at] = used
    items = [item for item in records if start <= item[0] < stops_at
             and (row["product"] != "codex" or item[1] in row.get("_resetMembers", (end,)))
             and in_pool(item[2], row.get("modelScope"))]
    count = len(items)
    by_model = defaultdict(lambda: [0, 0, None])
    for _, _, model, value, _, _ in items:
        item = by_model[model]
        item[0] += 1
        if value is None:
            item[1] += 1
        else:
            item[2] = (item[2] or Decimal(0)) + value
    latest = items[-1][0] if items else None
    # Keep a cost trend even when the provider only exposes one quota reading.
    # Each cost sample is anchored to an actual request, never to a bucket edge.
    cost_points = {}
    for item in items:
        cost_points[int((item[0] - start) // (12 * 3600))] = item[0]
    for stamp in thin(sorted(cost_points.values()), limit=12):
        points.setdefault(stamp, None)
    if latest is not None and (not points or latest > max(points)):
        points[latest] = None
    values, index, missing, matched = [], 0, 0, 0
    total = None
    value_sources = set()
    for at, used in sorted(points.items()):
        while index < count and items[index][0] <= at:
            value = items[index][3]
            if value is None:
                missing += 1
            else:
                total = (total or Decimal(0)) + value
                value_sources.add(items[index][-1])
            matched += items[index][-2]
            index += 1
        values.append({
            "id": alias(row["id"], utc(at)), "at": utc(at),
            "usedPercent": str(used) if used is not None else None,
            "valuedUsd": usd(total) if used is None or at <= cutoff else None,
            "unpricedCount": missing if index else None, "resetEpoch": row["id"], "breakBefore": False,
            "requestCount": index,
        })
    if value_sources:
        if "official_ultrafast" in value_sources:
            sources = "T3 费率表 + OpenAI Ultrafast 公示费率"
            if value_sources & {"cc_tier", "cc_ledger"}:
                sources += " + CC Switch 留痕费率"
        else:
            sources = "t3_rates_cc_verified" if value_sources != {"table"} else "t3_table_window_rates"
        row["pricingSource"] = sources
    row.update(observations=trend_points(values), coveredRequests=count, ccMatchedRequests=matched,
               unassignedRequests=sum(start <= at < stops_at for at in gaps),
               coverage="local_bound", coverageLabel="windows_bound_partial")
    row["modelBreakdown"] = [
        {"model": model, "requests": requests, "unpricedCount": missing,
         "valuedUsd": usd(value)}
        for model, (requests, missing, value) in sorted(by_model.items())
    ]
    if count or row.get("modelScope") != "unmapped_subpool":
        row.pop("evidenceGap", None)


def collect_values(home, path, series, reports, sources, alias, now):
    settings = json_file(home / "settings.json")
    by_source = {row["id"]: row.get("accountAlias") for row in sources}
    aliases = {report["instance"]: by_source.get(alias(report["driver"], "windows", report["instance"]))
               for report in reports if report["origin"] == "windows"}
    roots, by_instance = account_roots(settings, reports, aliases)
    since, through = now.timestamp() - HISTORY, now.timestamp()
    events, quota, unmatched, pricing_at, cutoff = ledger(home, roots, by_instance, since, through)
    prior = read_prior(path, since)
    rows = history_rows(series, quota, prior, alias)
    epochs = defaultdict(set)
    for row in rows:
        epochs[row["accountAlias"], row["poolId"]].add(epoch(row["windowStartAt"]))
    for row in rows:
        account = row["accountAlias"]
        start, end = epoch(row["windowStartAt"]), epoch(row["windowEndAt"])
        newer = [stamp for stamp in epochs[account, row["poolId"]] if stamp is not None and start < stamp < end]
        if newer:
            row["closedAt"] = utc(min(newer))
        if account not in by_instance.values():
            continue
        row["attributionBasis"] = ("codex_account_and_reset_epoch" if row["product"] == "codex"
                                   else "claude_registered_config_and_native_session")
        row["pricingAsOf"] = pricing_at
        value_observations(row, events[account], unmatched.get(account, ()), cutoff, alias)
        row.pop("_resetMembers", None)
    rows.sort(key=lambda row: row["windowEndAt"], reverse=True)
    per_pool = defaultdict(int)
    retained = []
    for row in rows:
        identity = row["accountAlias"], row["poolId"]
        if per_pool[identity] < 4 and row["observations"]:
            retained.append(row)
            per_pool[identity] += 1
    save_prior(path, retained)
    return retained
