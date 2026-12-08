"""Independent deadline-review seat for the anonymous staging cabinet.

The review seat is deliberately separate from the gateway flow:

* it holds its own HMAC key (``review.key``), so a gateway ticket can never be
  replayed as a review commission and vice versa;
* its standing material (deadline rule, outage/closure notice, allowed objection
  window) is published under the review directory, not derived from uploads;
* its evidence is a *redacted* case bundle: segment bodies never leave the
  cabinet, wireless routes appear only as route fingerprints, and the bundle
  contains exactly the one commissioned order (a neighbour's cell is invisible);
* every sealed checkpoint is additionally pinned in a case-scoped git side tree
  (``refs/cases/<rid>/seal``) whose blobs carry only hashes and timestamps.

The clock is the same ``ANON_STATION_NOW`` knob the rest of the station uses, so
a deadline dispute can be replayed deterministically.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List

from .clockutil import iso, now
from .errors import ReviewAuthError, ReviewRuleError, ValidationError
from .security import sign_token, verify_token, write_private_json
from .store import Store, write_json_atomic

NOTICE_FILE = "notice.json"
OBJECTIONS_DIR = "objections"
SEALS_DIR = "seals"
COMMISSIONS_DIR = "commissions"
DECISIONS_DIR = "decisions"
EVIDENCE_REPO_DIR = "evidence.git"
TIMELINE_RULES = ("R1_REALTIME_COMPLETE", "R2_SEALED_RETROACTIVE")


# ---------------------------------------------------------------------------
# Review-seat key and canonical signing
# ---------------------------------------------------------------------------

def _review_key(store: Store) -> bytes:
    path = store.root / "review.key"
    store.root.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return path.read_bytes().strip()
    key = hashlib.sha256(store.key() + b"independent-review-seat").digest().hex().encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(key)
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    os.chmod(path, 0o600)
    return key


def _canonical(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _hmac_hex(payload: Any, key: bytes) -> str:
    return hmac.new(key, _canonical(payload), hashlib.sha256).hexdigest()


def _review_dir(store: Store, name: str) -> Path:
    path = store.root / "review" / name
    path.mkdir(parents=True, exist_ok=True)
    return path


def _load_notice(store: Store) -> Dict[str, Any]:
    path = store.root / "review" / NOTICE_FILE
    if not path.exists():
        raise ReviewRuleError(
            "no deadline/closure notice has been published by the review seat",
            expected_command="review-notice",
        )
    notice = json.loads(path.read_text(encoding="utf-8"))
    key = _review_key(store)
    supplied = notice.pop("notice_hmac", None)
    if not supplied or not hmac.compare_digest(supplied, _hmac_hex(notice, key)):
        raise ReviewRuleError("stored notice fails its integrity check")
    return notice


# ---------------------------------------------------------------------------
# Case-scoped git side tree
# ---------------------------------------------------------------------------

class EvidenceRepo:
    """A bare repository holding only redacted, case-scoped checkpoint blobs."""

    def __init__(self, store: Store) -> None:
        self.repo = store.root / "review" / EVIDENCE_REPO_DIR

    def _git(self, *args: str, env_extra: Dict[str, str] | None = None) -> str:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", str(self.repo)),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "review-seat",
            "GIT_AUTHOR_EMAIL": "review-seat@anon-station.local",
            "GIT_COMMITTER_NAME": "review-seat",
            "GIT_COMMITTER_EMAIL": "review-seat@anon-station.local",
        }
        env.update(env_extra or {})
        proc = subprocess.run(
            ["git", f"--git-dir={self.repo}", *args],
            text=True,
            capture_output=True,
            env=env,
        )
        if proc.returncode != 0:
            raise ReviewRuleError(
                "evidence side-tree git operation failed",
                argv=list(args),
                stderr=proc.stderr.strip(),
            )
        return proc.stdout.strip()

    def ensure(self) -> None:
        if (self.repo / "HEAD").exists():
            return
        self.repo.mkdir(parents=True, exist_ok=True)
        self._git("init", "--bare", str(self.repo))

    def _rev_parse_quiet(self, ref: str) -> str:
        """rev-parse exits non-zero (with empty output) when the ref is absent."""
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", str(self.repo)),
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        proc = subprocess.run(
            ["git", f"--git-dir={self.repo}", "rev-parse", "--verify", "--quiet", ref],
            text=True,
            capture_output=True,
            env=env,
        )
        return proc.stdout.strip() if proc.returncode == 0 else ""

    def case_ref(self, rid: str) -> str:
        return f"refs/cases/{rid}/seal"

    def commit_manifest(self, rid: str, manifest: Dict[str, Any], ts: int) -> Dict[str, str]:
        """Pin one redacted manifest under the order's own side-tree ref."""
        self.ensure()
        ref = self.case_ref(rid)
        # The per-case ref already namespaces the case; keep the tree flat so
        # a single `git mktree` can build it (nested paths would need nested
        # tree objects).
        blob_name = f"{manifest['seal_id']}.json"
        proc = subprocess.run(
            ["git", f"--git-dir={self.repo}", "hash-object", "-w", "--stdin"],
            # The committed blob is the unsigned, pre-pin checkpoint body; the
            # local seal file adds the git pin and the outer HMAC.
            input=json.dumps(
                {k: v for k, v in manifest.items() if k != "manifest_hmac"},
                sort_keys=True,
                separators=(",", ":"),
            ),
            text=True,
            capture_output=True,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", str(self.repo)),
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        if proc.returncode != 0:
            raise ReviewRuleError("git hash-object failed", stderr=proc.stderr.strip())
        blob_id = proc.stdout.strip()

        tree_input = f"100644 blob {blob_id}\t{blob_name}\n"
        ref = self.case_ref(rid)
        existing = self._rev_parse_quiet(ref)
        if existing:
            # Carry every earlier seal blob forward so the side tree is the
            # complete append-only history of this one case.
            parent_tree = self._git("rev-parse", f"{existing}^{{tree}}")
            ls = subprocess.run(
                ["git", f"--git-dir={self.repo}", "ls-tree", parent_tree],
                text=True,
                capture_output=True,
                env={"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1"},
            )
            if ls.returncode != 0:
                raise ReviewRuleError("git ls-tree failed", stderr=ls.stderr.strip())
            for line in ls.stdout.splitlines():
                meta, name = line.split("\t", 1)
                mode, kind, old_blob = meta.split()
                if name == blob_name:
                    continue
                tree_input += f"{mode} {kind} {old_blob}\t{name}\n"
        proc = subprocess.run(
            ["git", f"--git-dir={self.repo}", "mktree"],
            input=tree_input,
            text=True,
            capture_output=True,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", str(self.repo)),
                "GIT_CONFIG_NOSYSTEM": "1",
            },
        )
        if proc.returncode != 0:
            raise ReviewRuleError("git mktree failed", stderr=proc.stderr.strip())
        tree_id = proc.stdout.strip()

        parent_args: List[str] = []
        if existing:
            parent_args = ["-p", existing]
        date_env = {
            "GIT_AUTHOR_DATE": f"@{ts} +0000",
            "GIT_COMMITTER_DATE": f"@{ts} +0000",
        }
        commit_id = self._git(
            "commit-tree", tree_id, *parent_args,
            "-m", f"sealed checkpoint {manifest['seal_id']} for {rid}",
            env_extra=date_env,
        )
        self._git("update-ref", ref, commit_id)
        return {"ref": ref, "commit": commit_id, "blob": blob_id, "tree": tree_id}

    def verify_manifest_blob(self, rid: str, manifest: Dict[str, Any]) -> bool:
        """Re-hash the stored blob and compare it with the *pre-pin* manifest.

        The blob is committed before its own git pin exists, so verification
        strips the pin and the outer signature back to the committed form.
        """
        self.ensure()
        proc = subprocess.run(
            ["git", f"--git-dir={self.repo}", "cat-file", "blob", manifest["git"]["blob"]],
            text=True,
            capture_output=True,
            env={"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1"},
        )
        if proc.returncode != 0:
            return False
        try:
            stored = json.loads(proc.stdout)
        except json.JSONDecodeError:
            return False
        committed_form = {
            k: v for k, v in manifest.items() if k not in {"git", "manifest_hmac"}
        }
        return _canonical(stored) == _canonical(committed_form)

    def ref_head(self, rid: str) -> str | None:
        self.ensure()
        return self._rev_parse_quiet(self.case_ref(rid)) or None


# ---------------------------------------------------------------------------
# Published standing material: deadline rule + closure/outage notice
# ---------------------------------------------------------------------------

def publish_notice(
    store: Store,
    *,
    deadline_at: int,
    outage_starts_at: int,
    outage_ends_at: int,
    objection_opens_at: int,
    objection_closes_at: int,
    basis_text: str,
) -> Dict[str, Any]:
    if not (outage_starts_at < outage_ends_at):
        raise ValidationError("outage window must start before it ends")
    if not (objection_opens_at < objection_closes_at):
        raise ValidationError("objection window must open before it closes")
    if deadline_at < 0:
        raise ValidationError("deadline_at must be a non-negative epoch")
    ts = now()
    notice = {
        "schema": "review-seat-notice/1",
        "published_at": ts,
        "published_iso": iso(ts),
        "deadline_at": int(deadline_at),
        "deadline_iso": iso(deadline_at),
        "outage": {
            "starts_at": int(outage_starts_at),
            "ends_at": int(outage_ends_at),
            "starts_iso": iso(outage_starts_at),
            "ends_iso": iso(outage_ends_at),
        },
        "objection_window": {
            "opens_at": int(objection_opens_at),
            "closes_at": int(objection_closes_at),
            "opens_iso": iso(objection_opens_at),
            "closes_iso": iso(objection_closes_at),
        },
        "rules": list(TIMELINE_RULES),
        "signoff_time_is_not_arrival": True,
        "basis_text": basis_text.strip() or "Deadline rule and on-site closure notice.",
    }
    notice["notice_hmac"] = _hmac_hex(notice, _review_key(store))
    path = store.root / "review" / NOTICE_FILE
    write_json_atomic(path, notice)
    public = dict(notice)
    return {"ok": True, "notice": public, "path": str(path)}


# ---------------------------------------------------------------------------
# Objection standing: only the order's ticket holder may open a case
# ---------------------------------------------------------------------------

def _objection_path(store: Store, rid: str) -> Path:
    return _review_dir(store, OBJECTIONS_DIR) / f"{rid}.json"


def file_objection(store: Store, ticket: str, summary: str) -> Dict[str, Any]:
    key = store.key()
    payload = verify_token(ticket, key, expected_type="ticket")
    rid = payload["rid"]
    ts = now()
    notice = _load_notice(store)
    window = notice["objection_window"]
    if not (int(window["opens_at"]) <= ts <= int(window["closes_at"])):
        raise ReviewRuleError(
            "objection filed outside the window granted by the review seat",
            window=window,
            now=ts,
        )

    cabinet = store.read_cabinet()
    order = cabinet["orders"].get(rid)
    if order is None:
        raise ReviewAuthError("ticket does not match any cabinet order", rid=rid)
    if order.get("ticket_hash") and order["ticket_hash"] != hashlib.sha256(ticket.encode("utf-8")).hexdigest():
        raise ReviewAuthError("ticket does not match this order", rid=rid)

    path = _objection_path(store, rid)
    if path.exists():
        record = json.loads(path.read_text(encoding="utf-8"))
        record["renewed_at"] = ts
        record["renewed_iso"] = iso(ts)
        write_json_atomic(path, record)
        return {"ok": True, "duplicate_objection": True, "objection": record}

    record = {
        "schema": "review-objection/1",
        "rid": rid,
        "filed_at": ts,
        "filed_iso": iso(ts),
        "ticket_fingerprint": order.get("ticket_hash"),
        "summary": summary.strip() or "Deadline objection.",
        "status": "open",
    }
    write_json_atomic(path, record)

    def mutate(cab: Dict[str, Any]) -> None:
        target = cab["orders"].get(rid)
        if target is not None:
            target["review"] = {
                **(target.get("review") or {}),
                "objection_filed_at": ts,
                "objection_filed_iso": iso(ts),
            }

    store.update(mutate)
    return {"ok": True, "duplicate_objection": False, "objection": record}


def _require_objection_on_file(store: Store, rid: str) -> Dict[str, Any]:
    """Standing comes from a filed objection; its later grant/deny does not
    revoke the commission needed to restore or re-read the case."""
    path = _objection_path(store, rid)
    if not path.exists():
        raise ReviewAuthError(
            "no objection on file grants standing for this case",
            rid=rid,
        )
    return json.loads(path.read_text(encoding="utf-8"))


def _require_open_objection(store: Store, rid: str) -> Dict[str, Any]:
    record = _require_objection_on_file(store, rid)
    if record.get("status") != "open":
        raise ReviewRuleError("the objection case is not open", rid=rid, status=record.get("status"))
    return record


# ---------------------------------------------------------------------------
# Sealed in-house checkpoint (no artwork bodies, no routes)
# ---------------------------------------------------------------------------

def _route_fingerprint(channel: str | None, key: bytes) -> str:
    if not channel:
        return None
    return "route:" + hashlib.sha256(key + channel.encode("utf-8")).hexdigest()[:16]


def _redacted_order(order: Dict[str, Any], key: bytes) -> Dict[str, Any]:
    """Everything a reviewer may see: hashes and times, never bodies/routes."""
    segments = {
        str(index): {
            "index": int(index),
            "sha256": item["sha256"],
            "received_at": item["received_at"],
            "received_iso": item["received_iso"],
        }
        for index, item in sorted(order.get("segments", {}).items(), key=lambda kv: int(kv[0]))
    }
    channel_history = [
        {
            "at": event["at"],
            "time": event["time"],
            "event": event["event"],
            "route_fingerprint": _route_fingerprint(
                event.get("channel") or event.get("to_channel"), key
            ),
        }
        for event in order.get("channel_history", [])
    ]
    return {
        "rid": order["rid"],
        "slot": order.get("slot"),
        "state": order.get("state"),
        "policy": order.get("policy"),
        "segments_total": int(order["segments_total"]),
        "segments": segments,
        "received_indexes": sorted(int(k) for k in order.get("segments", {})),
        "missing_indexes": [
            i for i in range(int(order["segments_total"])) if str(i) not in order.get("segments", {})
        ],
        "created_at": order.get("created_at"),
        "created_iso": order.get("created_iso"),
        "completed_at": order.get("completed_at"),
        "completed_iso": order.get("completed_iso"),
        "delivered_at": order.get("delivered_at"),
        "delivered_iso": order.get("delivered_iso"),
        "partial_expires_at": order.get("partial_expires_at"),
        "channel_history": channel_history,
        "package_sha256": order.get("package_sha256"),
    }


def _order_timeline(order: Dict[str, Any], key: bytes) -> Dict[str, Any]:
    """The four time-ordered phases the task asks to keep separate."""
    received = [
        {
            "phase": "segment_received",
            "index": int(index),
            "sha256": item["sha256"],
            "at": item["received_at"],
            "time": item["received_iso"],
        }
        for index, item in sorted(order.get("segments", {}).items(), key=lambda kv: int(kv[0]))
    ]
    occupancy = {
        "phase": "slot_occupied",
        "slot": order.get("slot"),
        "at": order.get("created_at"),
        "time": order.get("created_iso"),
    }
    handoffs = [
        {
            "phase": "line_handoff",
            "at": event["at"],
            "time": event["time"],
            "event": event["event"],
            "route_fingerprint": _route_fingerprint(
                event.get("channel") or event.get("to_channel"), key
            ),
        }
        for event in order.get("channel_history", [])
        if event["event"] != "reserved"
    ]
    completion = {
        "phase": "all_segments_present",
        "at": order.get("completed_at"),
        "time": order.get("completed_iso"),
    }
    signoff = {
        "phase": "final_signoff",
        "at": order.get("delivered_at"),
        "time": order.get("delivered_iso"),
        "note": "signature time is never treated as segment arrival time",
    }
    return {
        "slot_occupancy": occupancy,
        "segment_arrivals": received,
        "line_handoffs": handoffs,
        "completion": completion,
        "final_signoff": signoff,
    }


def seal_checkpoint(store: Store, rid: str, label: str | None = None) -> Dict[str, Any]:
    cabinet = store.read_cabinet()
    order = cabinet["orders"].get(rid)
    if order is None:
        raise ReviewRuleError("no such cabinet order", rid=rid)
    notice = _load_notice(store)
    ts = now()
    key = _review_key(store)
    redacted = _redacted_order(order, store.key())
    manifest = {
        "schema": "review-seal/1",
        "seal_id": "SEAL-" + hashlib.sha256(
            _canonical({"rid": rid, "at": ts, "order": redacted})
        ).hexdigest()[:16].upper(),
        "sealed_at": ts,
        "sealed_iso": iso(ts),
        "rid": rid,
        "label": label or "in-house checkpoint",
        "notice_deadline_at": notice["deadline_at"],
        "notice_outage": notice["outage"],
        "order": redacted,
    }
    # Stage 1: pin the unsigned, pre-pin checkpoint body in the case side tree.
    git_pin = EvidenceRepo(store).commit_manifest(rid, manifest, ts)
    # Stage 2: attach the immutable git pin and sign the final local seal file.
    manifest["git"] = git_pin
    manifest["manifest_hmac"] = _hmac_hex(
        {k: v for k, v in manifest.items() if k != "manifest_hmac"}, key
    )
    seal_path = _review_dir(store, SEALS_DIR) / f"{rid}-{manifest['seal_id']}.json"
    write_json_atomic(seal_path, manifest)

    def mutate(cab: Dict[str, Any]) -> None:
        target = cab["orders"].get(rid)
        if target is not None:
            target.setdefault("review", {}).setdefault("seals", []).append(
                {
                    "seal_id": manifest["seal_id"],
                    "sealed_at": ts,
                    "sealed_iso": iso(ts),
                    "manifest_hmac": manifest["manifest_hmac"],
                    "git_ref": git_pin["ref"],
                    "git_commit": git_pin["commit"],
                }
            )

    store.update(mutate)
    return {"ok": True, "seal": manifest, "path": str(seal_path)}


def _latest_seal(store: Store, rid: str) -> Dict[str, Any] | None:
    seals = sorted(
        (_review_dir(store, SEALS_DIR)).glob(f"{rid}-*.json"),
        key=lambda p: p.stat().st_mtime,
    )
    if not seals:
        return None
    return json.loads(seals[-1].read_text(encoding="utf-8"))


def _verify_seal(store: Store, seal: Dict[str, Any]) -> bool:
    key = _review_key(store)
    supplied = seal.get("manifest_hmac")
    body = {k: v for k, v in seal.items() if k != "manifest_hmac"}
    if not supplied or not hmac.compare_digest(supplied, _hmac_hex(body, key)):
        return False
    return EvidenceRepo(store).verify_manifest_blob(seal["rid"], seal)


# ---------------------------------------------------------------------------
# Case-scoped review commission (valid for exactly one order/case)
# ---------------------------------------------------------------------------

def issue_commission(store: Store, rid: str, scope_note: str | None = None) -> Dict[str, Any]:
    _require_open_objection(store, rid)
    cabinet = store.read_cabinet()
    if rid not in cabinet["orders"]:
        raise ReviewRuleError("no such cabinet order", rid=rid)
    ts = now()
    token = sign_token(
        {
            "typ": "review_commission",
            "rid": rid,
            "iat": ts,
            "scope": "single_case",
            "scope_note": scope_note or "deadline review for the commissioned case only",
        },
        _review_key(store),
    )
    record = {
        "schema": "review-commission/1",
        "rid": rid,
        "issued_at": ts,
        "issued_iso": iso(ts),
        "commission": token,
        "scope": "single_case",
    }
    write_private_json(_review_dir(store, COMMISSIONS_DIR) / f"{rid}.json", record)
    return {"ok": True, **record}


def _load_commission(store: Store, commission: str) -> Dict[str, Any]:
    payload = verify_token(commission, _review_key(store), expected_type="review_commission")
    rid = payload["rid"]
    _require_objection_on_file(store, rid)
    path = _review_dir(store, COMMISSIONS_DIR) / f"{rid}.json"
    if not path.exists():
        raise ReviewAuthError("commission token is not registered to an open case", rid=rid)
    registered = json.loads(path.read_text(encoding="utf-8"))
    if not hmac.compare_digest(registered["commission"], commission):
        raise ReviewAuthError("commission does not match the registered case token", rid=rid)
    return payload


# ---------------------------------------------------------------------------
# Redacted case bundle and the deadline evidence rule engine
# ---------------------------------------------------------------------------

def build_case_bundle(store: Store, commission: str) -> Dict[str, Any]:
    payload = _load_commission(store, commission)
    rid = payload["rid"]
    cabinet = store.read_cabinet()
    order = cabinet["orders"].get(rid)
    if order is None:
        raise ReviewRuleError("commissioned order no longer exists", rid=rid)
    notice = _load_notice(store)
    seal = _latest_seal(store, rid)
    seal_ok = _verify_seal(store, seal) if seal else False
    timeline = _order_timeline(order, store.key())
    redacted = _redacted_order(order, store.key())
    decision = (order.get("review") or {}).get("decision")
    return {
        "ok": True,
        "schema": "review-case-bundle/1",
        "commissioned_rid": rid,
        "scope": "this bundle contains exactly one case; other slots/orders are omitted",
        "standing_notice": {
            "deadline_at": notice["deadline_at"],
            "deadline_iso": notice["deadline_iso"],
            "outage": notice["outage"],
            "objection_window": notice["objection_window"],
            "rules": notice["rules"],
            "signoff_time_is_not_arrival": notice["signoff_time_is_not_arrival"],
        },
        "redacted_order": redacted,
        "timeline": timeline,
        "seal": None
        if seal is None
        else {
            "seal_id": seal["seal_id"],
            "sealed_at": seal["sealed_at"],
            "sealed_iso": seal["sealed_iso"],
            "manifest_hmac": seal["manifest_hmac"],
            "git": seal["git"],
            "verified": seal_ok,
        },
        "existing_decision": decision,
        "redaction_note": "segment bodies, channel names and egress labels are not included",
    }


def evaluate_deadline(store: Store, rid: str) -> Dict[str, Any]:
    """Apply the house rules to arrival facts only.

    R1: all segments physically arrived by the deadline (real-time evidence).
    R2: a verified in-house sealed checkpoint proves the same arrival fact and
        the missing action was caused by the published outage (retroactive).
    A next-day sign-off can never substitute for the arrival fact, and a
    half-completed order stays late regardless of when assembly happened.
    """
    notice = _load_notice(store)
    cabinet = store.read_cabinet()
    order = cabinet["orders"].get(rid)
    if order is None:
        raise ReviewRuleError("no such cabinet order", rid=rid)
    deadline = int(notice["deadline_at"])
    arrivals = [int(item["received_at"]) for item in order.get("segments", {}).values()]
    total = int(order["segments_total"])
    have = len(order.get("segments", {}))
    last_arrival = max(arrivals) if arrivals else None
    # Snapshot of what was physically in the cabinet *when the deadline passed*;
    # a segment delivered late never counts toward the deadline-time picture.
    arrivals_by_deadline = [ts for ts in arrivals if ts <= deadline]
    have_by_deadline = len(arrivals_by_deadline)
    all_by_deadline = have == total and last_arrival is not None and last_arrival <= deadline
    half_by_deadline = 0 < have_by_deadline < total
    incomplete_at_deadline = have_by_deadline < total

    seal = _latest_seal(store, rid)
    seal_ok = _verify_seal(store, seal) if seal else False
    outage = notice["outage"]
    seal_during_outage = bool(
        seal and seal_ok and outage["starts_at"] <= int(seal["sealed_at"]) <= outage["ends_at"]
    )
    # What the contemporaneous checkpoint itself recorded at seal time.  R2
    # relies on this snapshot when the live log was only rebuilt after
    # reconnection and therefore carries post-outage registration timestamps.
    seal_order = (seal or {}).get("order") or {}
    seal_have = len(seal_order.get("segments", {}))
    seal_segments_complete = seal_have == total and total > 0
    seal_arrivals = [
        int(item["received_at"]) for item in seal_order.get("segments", {}).values()
    ]
    seal_all_by_deadline = bool(seal_arrivals) and max(seal_arrivals) <= deadline
    # A conflict means the live log and the seal disagree about content, so the
    # seal cannot be used to ratify anything.
    seal_conflicts = bool(
        seal_ok
        and seal_order
        and {
            (int(k), v["sha256"])
            for k, v in order.get("segments", {}).items()
        }
        != {
            (int(item["index"]), item["sha256"])
            for item in seal_order.get("segments", {}).values()
        }
    )
    # Re-registration marker: the live log was rebuilt after reconnection, and
    # the listed indexes carry post-outage registration stamps even though they
    # physically arrived earlier.  A genuinely late arrival has no marker.
    reregistration = (order.get("review") or {}).get("reregistered_after_outage") or {}
    reregistered_indexes = {int(i) for i in reregistration.get("indexes", [])}
    late_indexes = {
        int(k) for k, v in order.get("segments", {}).items()
        if int(v["received_at"]) > deadline
    }
    late_arrivals_are_reregistrations = bool(late_indexes) and late_indexes <= reregistered_indexes

    facts = {
        "rid": rid,
        "deadline_at": deadline,
        "segments_received": have,
        "segments_total": total,
        "segments_present_at_deadline": have_by_deadline,
        "last_segment_arrival_at": last_arrival,
        "all_segments_arrived_by_deadline": all_by_deadline,
        "only_half_arrived_by_deadline": half_by_deadline,
        "incomplete_at_deadline": incomplete_at_deadline,
        "verified_in_house_seal": seal_ok,
        "seal_taken_during_published_outage": seal_during_outage,
        "seal_records_complete_package_by_deadline": seal_segments_complete and seal_all_by_deadline,
        "seal_conflicts_with_live_log": seal_conflicts,
        "late_arrivals_are_post_outage_reregistrations": late_arrivals_are_reregistrations,
        "signoff_at": order.get("delivered_at"),
        "signoff_ignored_for_arrival": True,
    }

    if all_by_deadline:
        # R1: the live arrival log itself proves the complete package in real
        # time.  A next-day sign-off never enters this judgment.
        return {
            **facts,
            "admissible": True,
            "rule": "R1_REALTIME_COMPLETE",
            "reason": "every segment arrived before the deadline; next-day assembly/sign-off does not move that fact",
        }
    if late_indexes and not late_arrivals_are_reregistrations:
        # The live log contains a segment explicitly arriving after the
        # deadline with no re-registration marker: that is a genuine late
        # physical arrival, and no sealed snapshot can move it backwards.
        return {
            **facts,
            "admissible": False,
            "rule": None,
            "reason": "at least one segment genuinely arrived after the deadline; a sealed snapshot cannot move its arrival time",
        }
    if incomplete_at_deadline and not (
        seal_ok and seal_during_outage and seal_segments_complete and seal_all_by_deadline
    ):
        # Neither the live log nor a usable seal shows a complete package at the
        # deadline; a checkpoint cannot invent a segment that never arrived.
        return {
            **facts,
            "admissible": False,
            "rule": None,
            "reason": "the package was incomplete when the deadline passed; a seal cannot invent the missing part",
        }
    if seal_conflicts:
        # Live log and checkpoint disagree about content: no ratification.
        return {
            **facts,
            "admissible": False,
            "rule": None,
            "reason": "the sealed checkpoint conflicts with the live arrival record and cannot ratify the package",
        }
    if (
        have == total
        and seal_ok
        and seal_during_outage
        and seal_segments_complete
        and seal_all_by_deadline
        and late_arrivals_are_reregistrations
    ):
        # R2: the only "late" live entries are documented post-outage
        # re-registrations, and the verified in-house checkpoint proves a
        # complete, deadline-timely package existed during the published outage.
        return {
            **facts,
            "admissible": True,
            "rule": "R2_SEALED_RETROACTIVE",
            "reason": "a verified in-house checkpoint plus the published outage ratifies the complete item after reconnection",
        }
    return {
        **facts,
        "admissible": False,
        "rule": None,
        "reason": "no real-time or sealed evidence proves a complete package by the deadline",
    }


def decide_case(store: Store, commission: str) -> Dict[str, Any]:
    payload = _load_commission(store, commission)
    rid = payload["rid"]
    cabinet = store.read_cabinet()
    order = cabinet["orders"].get(rid)
    if order is None:
        raise ReviewRuleError("commissioned order no longer exists", rid=rid)
    existing = (order.get("review") or {}).get("decision")
    evaluation = evaluate_deadline(store, rid)

    if existing:
        return {
            "ok": True,
            "idempotent": True,
            "rid": rid,
            "decision": existing,
            "evaluation": evaluation,
        }

    ts = now()
    decision = {
        "schema": "review-decision/1",
        "rid": rid,
        "decided_at": ts,
        "decided_iso": iso(ts),
        "admissible": bool(evaluation["admissible"]),
        "applied_rule": evaluation["rule"],
        "reason": evaluation["reason"],
        "commission_rid": rid,
    }
    decision["decision_hmac"] = _hmac_hex(
        {k: v for k, v in decision.items() if k != "decision_hmac"}, _review_key(store)
    )
    write_json_atomic(_review_dir(store, DECISIONS_DIR) / f"{rid}.json", decision)

    objection = _objection_path(store, rid)
    obj = json.loads(objection.read_text(encoding="utf-8"))
    obj["status"] = "granted" if decision["admissible"] else "denied"
    obj["decided_at"] = ts
    write_json_atomic(objection, obj)

    def mutate(cab: Dict[str, Any]) -> None:
        target = cab["orders"].get(rid)
        if target is not None:
            target.setdefault("review", {})["decision"] = decision

    store.update(mutate)
    return {"ok": True, "idempotent": False, "rid": rid, "decision": decision, "evaluation": evaluation}


# ---------------------------------------------------------------------------
# Restore the seat at the cabinet face without admitting a second item
# ---------------------------------------------------------------------------

def restore_seat(store: Store, commission: str) -> Dict[str, Any]:
    payload = _load_commission(store, commission)
    rid = payload["rid"]
    decision_path = _review_dir(store, DECISIONS_DIR) / f"{rid}.json"
    if not decision_path.exists():
        raise ReviewRuleError("no recorded decision to restore; run review-decide first", rid=rid)
    decision = json.loads(decision_path.read_text(encoding="utf-8"))
    if not decision.get("admissible"):
        raise ReviewRuleError("the case was denied; no seat may be restored", rid=rid)
    ts = now()
    result: Dict[str, Any] = {}

    def mutate(cab: Dict[str, Any]) -> None:
        order = cab["orders"].get(rid)
        if order is None:
            raise ReviewRuleError("commissioned order no longer exists", rid=rid)
        slot_index = int(order["slot"])
        slot = cab["slots"][slot_index - 1]
        prior_restore = (order.get("review") or {}).get("restored_at")
        if prior_restore:
            result.update(
                {
                    "idempotent": True,
                    "slot": slot_index,
                    "restored_at": prior_restore,
                    "order_state": order["state"],
                }
            )
            return
        if slot.get("order_id") not in (None, rid):
            raise ReviewRuleError(
                "the original cell now holds a different case; refusing to overwrite",
                slot=slot_index,
                occupying_order=slot.get("order_id"),
            )
        order["state"] = "complete"
        order["restored_at"] = ts
        order["restored_iso"] = iso(ts)
        # The TTL clock must not instantly re-abandon the restored case.
        if order.get("partial_expires_at"):
            order["partial_expires_at"] = ts + max(3600, int(order["partial_expires_at"]) - ts)
        order.setdefault("events", []).append(
            {"at": ts, "time": iso(ts), "state": "complete",
             "message": "review seat restored after granted deadline objection"}
        )
        order.setdefault("review", {})["restored_at"] = ts
        order["review"]["restored_iso"] = iso(ts)
        slot["order_id"] = rid
        slot["state"] = "complete"
        result.update({"idempotent": False, "slot": slot_index, "restored_at": ts,
                       "order_state": "complete"})

    store.update(mutate)
    return {"ok": True, "rid": rid, **result}


def case_timeline(store: Store, commission: str) -> Dict[str, Any]:
    payload = _load_commission(store, commission)
    rid = payload["rid"]
    order = store.read_cabinet()["orders"].get(rid)
    if order is None:
        raise ReviewRuleError("commissioned order no longer exists", rid=rid)
    return {
        "ok": True,
        "rid": rid,
        "timeline": _order_timeline(order, store.key()),
        "evaluation": evaluate_deadline(store, rid),
    }
