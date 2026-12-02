"""Issue and confirm a phone invitation using the project's SSH management channel."""
import json
import secrets
import sys

import device
import manage


def issue_link():
    lifetime = 600
    # No browser holds a bearer token for this short-lived invitation issuer.
    owner = secrets.token_bytes(32)
    with device.phone_transaction() as (db, now):
        db.execute("INSERT INTO grants VALUES (?, 'session', ?)", (owner, now + lifetime + 30))
    try:
        invite = device.create_phone_invite(owner, {}, lifetime=lifetime)
    except Exception:
        with device.phone_transaction() as (db, _):
            db.execute("DELETE FROM grants WHERE hash=?", (owner,))
        raise
    return {"id":invite["id"], "expires":invite["expires"],
            "url":device.ORIGIN + "/device/phone.html#" + invite["ticket"]}


def handle_request(action, data):
    invite_id = data.get("id")
    if not isinstance(invite_id, str) or not device.DEVICE_ID.fullmatch(invite_id):
        return {"ok":False, "error":"invalid_invite"}
    with device.phone_transaction() as (db, now):
        row = db.execute("SELECT owner, expires, pending, approved FROM phone_invites WHERE id=? AND expires>?",
                         (invite_id, now)).fetchone()
        if row is None:
            paired = db.execute("SELECT 1 FROM phones JOIN grants ON phones.session=grants.hash "
                                "WHERE phones.id=? AND grants.kind='phone' AND grants.expires>?", (invite_id, now)).fetchone()
            return {"ok":bool(paired), "phase":"paired" if paired else "expired"}
        if action == "status":
            phase = "approved" if row["approved"] else ("requested" if row["pending"] else "waiting")
            return {"ok":True, "phase":phase, "expires":row["expires"]}
        owner = row["owner"]
    result = device.approve_phone(owner, {"id":invite_id, "code":data.get("code")})
    return result[1] if isinstance(result, tuple) else result


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("issue", "status", "approve"):
        raise SystemExit("Use issue, status or approve. Supply confirmation JSON on standard input.")
    try:
        answer = issue_link() if sys.argv[1] == "issue" else handle_request(sys.argv[1], json.load(sys.stdin))
    except manage.RequestError as error:
        answer = {"ok":False, "error":error.code}
    print(json.dumps(answer))
