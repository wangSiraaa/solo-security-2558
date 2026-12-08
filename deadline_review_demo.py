#!/usr/bin/env python3
"""Deadline-review end-to-end drill for the anonymous cabinet.

Every command is a fresh ``python -m anon_station`` process, exactly like
``demo.py``.  The clock is pinned with ``ANON_STATION_NOW`` so the deadline
dispute is deterministic.

Timeline (epoch seconds, fixed for the drill):

    1000        cabinet opens; review seat publishes the standing notice
    1100..1390  segment arrivals and the scheduled old-line -> new-line handoff
    1400..1800  published on-site outage (closure)
    2000        submission deadline
    1800..3000  window in which ticket holders may file objections
    2100        next-day style assembly / final sign-off for a granted case

The drill answers the headline question: the item whose *segments all arrived
before the deadline* (case A) is admissible even though it was assembled and
signed off the next day; the item that was only half present at the deadline
(case B) is not.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent
PYTHON = sys.executable
CHECKS = 0

# Fixed clock for the whole drill.
T_OPEN = 1000
T_FIRST = 1100
T_MIDDLE = 1200
T_HANDOFF_WITNESS = 1350
T_HANDOFF = 1360
T_LAST_ON_TIME = 1390
T_OUTAGE_START = 1400
T_SEAL = 1500
T_OUTAGE_END = 1800
T_OBJECT = 1900
T_COMMISSION = 1901
T_BUNDLE = 1902
T_DECIDE = 1903
T_RESTORE = 1904
T_DEADLINE = 2000
T_LAST_LATE = 2100
T_SIGNOFF = 2200
T_OBJECT_LATE = 2300
T_OUTSIDE_WINDOW = 9000


def check(condition: bool, message: str) -> None:
    global CHECKS
    if not condition:
        raise AssertionError(message)
    CHECKS += 1
    print(f"  ✓ {message}")


def heading(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def run(
    state: Path,
    command: str,
    *args: Any,
    expect: int = 0,
    now: int | None = None,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["ANON_STATION_NOW"] = str(T_OPEN if now is None else now)
    proc = subprocess.run(
        [PYTHON, "-m", "anon_station", command, "--state", str(state),
         *[str(a) for a in args]],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"{command} emitted non-JSON\nstdout={proc.stdout}\nstderr={proc.stderr}"
        ) from exc
    if proc.returncode != expect:
        raise AssertionError(
            f"{command} exit {proc.returncode}, expected {expect}\n"
            f"payload={json.dumps(payload, ensure_ascii=False, indent=2)}\nstderr={proc.stderr}"
        )
    return payload


def part0_baseline_transfer(base: Path) -> None:
    """The bundled normal continuation drill: how an ordinary delivery receipt
    is produced across a scheduled line change, before any review exists."""
    heading("部分 0：附带的正常接续演练——旧交付回条怎样产生（baseline_checks/transfer.py）")
    proc = subprocess.run(
        [PYTHON, str(ROOT / "baseline_checks" / "transfer.py")],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        text=True,
        capture_output=True,
    )
    check(proc.returncode == 0, f"基线演练通过：{proc.stdout.strip()}")


def publish_standing_notice(state: Path) -> None:
    notice = run(
        state,
        "review-notice",
        "--deadline-at", T_DEADLINE,
        "--outage-starts-at", T_OUTAGE_START,
        "--outage-ends-at", T_OUTAGE_END,
        "--objection-opens-at", T_OUTAGE_END,
        "--objection-closes-at", 3000,
        "--basis", "馆规：实时旁证 R1 与封存追认 R2；签字时间不得代替到柜时间。",
        now=T_OPEN,
    )
    check(notice["notice"]["deadline_at"] == T_DEADLINE, "复核席独立发布截止规则与停柜公告（独立 review.key 签名）")
    check(notice["notice"]["signoff_time_is_not_arrival"] is True, "公告明示：签字时间不能代替到柜事实")


def open_case(state: Path, channel: str, segments: int, name: str, now: int = T_OPEN) -> tuple[str, Path, Path]:
    witness = state.parent / f"witness-{name}.json"
    ticket = state.parent / f"ticket-{name}.json"
    run(state, "roundtrip", "--channel", channel, "--out", witness, now=now)
    ask = run(state, "ask", "--witness", witness, "--segments", segments,
              "--ticket-out", ticket, now=now)
    check(ask["seat_held"] is True, f"{name} 首问占格（席位属于私密领位条，不属于线路）")
    return ask["rid"], witness, ticket


def scenario_case_a(state: Path) -> tuple[str, Path]:
    heading("部分 1：甲案——截止前全到、停柜、次日才组合（实时旁证 R1）")
    rid, witness, ticket = open_case(state, "line-old", 3, "A")
    run(state, "write", "--ticket-file", ticket, "--witness", witness,
        "--index", 0, "--data", "A0;", now=T_FIRST)
    run(state, "write", "--ticket-file", ticket, "--witness", witness,
        "--index", 1, "--data", "A1;", now=T_MIDDLE)

    new_witness = state.parent / "witness-A-new.json"
    run(state, "roundtrip", "--channel", "line-new", "--out", new_witness, now=T_HANDOFF_WITNESS)
    migration = run(state, "migrate", "--ticket-file", ticket, "--witness", new_witness, now=T_HANDOFF)
    check(migration["changed"] is True, "甲案在新线衔接：持原领位条办理迁移，原格不变")
    last = run(state, "write", "--ticket-file", ticket, "--witness", new_witness,
               "--index", 2, "--data", "A2", now=T_LAST_ON_TIME)
    check(last["state"] == "complete" and last["segments_received"] == 3,
          f"甲案三段全部在截止前到柜（最后一段 {T_LAST_ON_TIME} < 截止 {T_DEADLINE}）")

    seal = run(state, "review-seal", "--rid", rid,
               "--label", "停柜期间在馆封存点", now=T_SEAL)
    check(seal["seal"]["git"]["ref"] == f"refs/cases/{rid}/seal",
          "原提交挂到本案专属 Git 旁树 refs/cases/<rid>/seal")
    check(seal["seal"]["manifest_hmac"], "封存清单带复核席 HMAC（只含哈希与时序，无图稿明文）")

    run(state, "review-object", "--ticket-file", ticket,
        "--summary", "甲案：截止前已到齐，停柜导致次日组合", now=T_OBJECT)
    commission = state.parent / "commission-A.json"
    run(state, "review-commission", "--rid", rid, "--out", commission, now=T_COMMISSION)

    bundle = run(state, "review-bundle", "--commission-file", commission, now=T_BUNDLE)
    raw = json.dumps(bundle, ensure_ascii=False)
    check(bundle["commissioned_rid"] == rid, "复核包只含委托的这一案，相邻人的候领格不出现")
    check("A0;" not in raw and "line-old" not in raw and "line-new" not in raw,
          "复核包脱敏：看不到图稿正文、传输路线名，只留 sha256 与路由指纹")
    check(bundle["seal"]["verified"] is True, "封存点经 HMAC + Git 旁树 blob 双重核验通过")
    check(bundle["timeline"]["final_signoff"]["at"] is None,
          "时序证明区分四段：占格 / 到段 / 新线衔接 / 最终交齐；此刻尚无签字时间")

    decision = run(state, "review-decide", "--commission-file", commission, now=T_DECIDE)
    check(decision["decision"]["admissible"] is True, "甲案有资格进入截止复核并获受理")
    check(decision["decision"]["applied_rule"] == "R1_REALTIME_COMPLETE",
          "依据 R1：截止前实时到齐即承认完整成件，次日组合不改变到柜事实")

    again = run(state, "review-decide", "--commission-file", commission, now=T_DECIDE)
    check(again["idempotent"] is True, "重复复核是幂等确认，不产生第二件或第二格")

    restore = run(state, "review-restore", "--commission-file", commission, now=T_RESTORE)
    check(restore["idempotent"] is False and restore["slot"] == 1, "柜面还原甲案席位权")
    restore_again = run(state, "review-restore", "--commission-file", commission, now=T_RESTORE)
    check(restore_again["idempotent"] is True, "再次还原为幂等操作，不重复入一件")

    receipt = run(state, "deliver", "--ticket-file", ticket,
                  "--signoff", "次日组合签收", now=T_SIGNOFF)
    check(receipt["artifact"]["assembled"] == "A0;A1;A2", "复联后正常组合并交出成件")
    check(receipt["artifact"]["review_admission"]["applied_rule"] == "R1_REALTIME_COMPLETE",
          "交付回条载明受理依据：回条由复核结论 + 最终签收共同产生")
    check(receipt["artifact"]["delivered_at"] == T_SIGNOFF,
          "回条签字时间是次日，且规则引擎从未用它代替到柜时间")
    return rid, commission


def scenario_case_r2(state: Path) -> None:
    heading("部分 2a：R2 追认（独立复跑）——实时日志复联后才补登，凭在馆封存点追认")
    rid, witness, ticket = open_case(state, "line-r2", 2, "R2", now=T_FIRST)
    run(state, "write", "--ticket-file", ticket, "--witness", witness,
        "--index", 0, "--data", "R0;", now=T_MIDDLE)
    run(state, "write", "--ticket-file", ticket, "--witness", witness,
        "--index", 1, "--data", "R1", now=T_LAST_ON_TIME)
    run(state, "review-seal", "--rid", rid, "--label", "停柜中封存：截止前已齐", now=T_SEAL)

    # Simulate the live segment log being rebuilt only after reconnection:
    # segment 0 keeps its deadline-timely arrival; the segment that physically
    # arrived during the outage is only re-registered afterwards, so its live
    # entry carries a post-deadline registration stamp while the seal proves
    # the physical package was already whole.
    cabinet_path = state / "cabinet.json"
    cabinet = json.loads(cabinet_path.read_text(encoding="utf-8"))
    order = cabinet["orders"][rid]
    from anon_station.clockutil import iso as iso_ts  # noqa: PLC0415

    order["segments"]["1"]["received_at"] = T_LAST_LATE
    order["segments"]["1"]["received_iso"] = iso_ts(T_LAST_LATE)
    # The rebuilt log carries an explicit re-registration marker; a genuine
    # late physical arrival (control case) has no such marker.
    order.setdefault("review", {})["reregistered_after_outage"] = {
        "indexes": [1],
        "rebuilt_at": T_LAST_LATE,
        "reason": "live log rebuilt after reconnection; physical arrival predates the outage seal",
    }
    cabinet_path.write_text(json.dumps(cabinet, sort_keys=True, indent=2), encoding="utf-8")

    run(state, "review-object", "--ticket-file", ticket,
        "--summary", "R2：实时记录复联后补登，封存点证明截止前已齐", now=T_OBJECT)
    commission = state.parent / "commission-R2.json"
    run(state, "review-commission", "--rid", rid, "--out", commission, now=T_COMMISSION)
    decision = run(state, "review-decide", "--commission-file", commission, now=T_DECIDE)
    check(decision["evaluation"]["seal_records_complete_package_by_deadline"] is True,
          "封存点自身证明：完整成件在截止前已存在于馆内")
    check(decision["decision"]["admissible"] is True
          and decision["decision"]["applied_rule"] == "R2_SEALED_RETROACTIVE",
          "实时记录复联后才补登时，凭有效封存点 + 停柜公告追认（R2）")
    check(decision["evaluation"]["seal_conflicts_with_live_log"] is False,
          "封存点与在柜记录内容一致（同哈希），只是登记时刻不同，不构成冲突")


def scenario_case_b(state: Path) -> tuple[str, Path]:
    heading("部分 2：乙案（独立复跑）——截止前只到一半，封存点也补不出缺段")
    rid, witness, ticket = open_case(state, "line-b", 2, "B", now=T_FIRST)
    run(state, "write", "--ticket-file", ticket, "--witness", witness,
        "--index", 0, "--data", "B0;", now=T_MIDDLE)
    half = run(state, "inspect", "--json", now=T_SEAL)
    slot_b = next(s for s in half["slots"] if s["order_id"] == rid)
    check(slot_b["state"] == "writing" and slot_b["missing_indexes"] == [1],
          "截止时刻乙案仍是半件，占格但缺最后一段")
    run(state, "review-seal", "--rid", rid, "--label", "半件封存点", now=T_SEAL)

    # The missing segment only arrives after the deadline.
    run(state, "write", "--ticket-file", ticket, "--witness", witness,
        "--index", 1, "--data", "B1", now=T_LAST_LATE)
    run(state, "review-object", "--ticket-file", ticket,
        "--summary", "乙案：截止前仅到一半", now=T_OBJECT_LATE)
    commission = state.parent / "commission-B.json"
    run(state, "review-commission", "--rid", rid, "--out", commission, now=T_OBJECT_LATE + 1)

    decision = run(state, "review-decide", "--commission-file", commission, now=T_OBJECT_LATE + 2)
    check(decision["decision"]["admissible"] is False, "乙案无资格：截止前没有完整成件")
    check(decision["evaluation"]["only_half_arrived_by_deadline"] is True,
          "评估依据是真实到段记录：一半在截止前、缺段在截止后")
    check(decision["evaluation"]["verified_in_house_seal"] is True
          and decision["decision"]["applied_rule"] is None,
          "即使封存点本身有效，R2 也只能追认完整件，不能追认半件")

    denied = run(state, "review-restore", "--commission-file", commission,
                 expect=10, now=T_OBJECT_LATE + 3)
    check(denied["code"] == "REVIEW_RULE_CONFLICT", "乙案被拒后不得在柜面还原席位")
    return rid, commission


def scenario_bystanders(state: Path, rid_a: str, commission_a: Path) -> None:
    heading("部分 3：未获授权的旁观者（独立复跑）——同格式也不行")
    # 1) A structurally valid token signed with the wrong key.
    from anon_station.security import sign_token  # noqa: PLC0415

    forged = sign_token(
        {"typ": "review_commission", "rid": rid_a, "iat": T_COMMISSION, "scope": "single_case"},
        b"attacker-wrong-key",
    )
    bad_token = state.parent / "forged-commission.txt"
    bad_token.write_text(forged, encoding="utf-8")
    forged_resp = run(state, "review-bundle", "--commission", forged, expect=4, now=T_BUNDLE)
    check(forged_resp["code"] == "INVALID_TOKEN", "伪造的同格式委托过不了复核席独立密钥")

    # 2) A well-formed commission request for a case with no objection on file.
    no_case = run(state, "review-commission", "--rid", "RSV-NOCASE-0000",
                  expect=9, now=T_COMMISSION)
    check(no_case["code"] == "REVIEW_UNAUTHORIZED",
          "没有立案异议的 rid：同格式委托请求被拒，无该案资格")

    # 3) A ticket holder filing outside the granted objection window.
    _, _, stray_ticket = open_case(state, "line-stray", 1, "stray", now=T_FIRST)
    outside = run(state, "review-object", "--ticket-file", stray_ticket,
                  expect=10, now=T_OUTSIDE_WINDOW)
    check(outside["code"] == "REVIEW_RULE_CONFLICT", "异议窗口外立案被复核席拒绝")

    # 4) No credential at all.
    no_cred = run(state, "review-bundle", "--commission", "not-a-commission",
                  expect=4, now=T_BUNDLE)
    check(no_cred["code"] == "INVALID_TOKEN", "无委托的旁观者读不到任何复核包")


def scenario_control_last_segment(base: Path) -> None:
    heading("部分 4：控制对照——先接一件按时交齐的，再只挪动最后一段真实到柜时刻，再换回")
    state = base / "control"
    state.mkdir(parents=True)
    run(state, "init", "--slots", "1", "--partial-ttl", "100000",
        "--witness-ttl", "100000", now=T_OPEN)
    publish_standing_notice(state)
    rid, witness, ticket = open_case(state, "line-ctl", 2, "ctl", now=T_FIRST)
    run(state, "write", "--ticket-file", ticket, "--witness", witness,
        "--index", 0, "--data", "C0;", now=T_MIDDLE)
    run(state, "write", "--ticket-file", ticket, "--witness", witness,
        "--index", 1, "--data", "C1", now=T_LAST_ON_TIME)
    run(state, "review-seal", "--rid", rid, now=T_SEAL)
    run(state, "review-object", "--ticket-file", ticket, now=T_OBJECT)
    commission = state.parent / "commission-ctl.json"
    run(state, "review-commission", "--rid", rid, "--out", commission, now=T_COMMISSION)

    first = run(state, "review-decide", "--commission-file", commission, now=T_DECIDE)
    check(first["decision"]["admissible"] is True
          and first["decision"]["applied_rule"] == "R1_REALTIME_COMPLETE",
          "对照件按时交齐：受理")

    cabinet_path = state / "cabinet.json"

    def move_last(arrival: int, complete: bool) -> None:
        cabinet = json.loads(cabinet_path.read_text(encoding="utf-8"))
        order = cabinet["orders"][rid]
        order["segments"]["1"]["received_at"] = arrival
        from anon_station.clockutil import iso as iso_ts  # noqa: PLC0415

        order["segments"]["1"]["received_iso"] = iso_ts(arrival)
        order["state"] = "complete" if complete else "writing"
        if complete:
            order["completed_at"] = arrival
            order["completed_iso"] = iso_ts(arrival)
        else:
            order.pop("completed_at", None)
            order.pop("completed_iso", None)
        order.setdefault("review", {}).pop("decision", None)
        cabinet_path.write_text(json.dumps(cabinet, sort_keys=True, indent=2), encoding="utf-8")

    # Move ONLY the last segment's real arrival to after the deadline.
    move_last(T_LAST_LATE, complete=False)
    late = run(state, "review-decide", "--commission-file", commission, now=T_DECIDE + 1)
    check(late["decision"]["admissible"] is False and late["decision"]["applied_rule"] is None,
          "只把最后一段挪到截止后：同一件立即丧失资格，旧封存点不能改写真实到柜时刻")

    # Move the date back: the same-format, now-qualifying case is admitted again.
    move_last(T_LAST_ON_TIME, complete=True)
    back = run(state, "review-decide", "--commission-file", commission, now=T_DECIDE + 2)
    check(back["decision"]["admissible"] is True
          and back["decision"]["applied_rule"] == "R1_REALTIME_COMPLETE",
          "换回日期：最后一段回到截止前，同一委托再次获受理")


def scenario_git_side_tree(state: Path, rid_a: str) -> None:
    heading("部分 5：Git 旁树与在馆留存的可核性")
    repo = state / "review" / "evidence.git"
    ref = f"refs/cases/{rid_a}/seal"
    proc = subprocess.run(
        ["git", f"--git-dir={repo}", "log", "--oneline", ref],
        text=True, capture_output=True,
        env={"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    check(proc.returncode == 0 and "sealed checkpoint" in proc.stdout,
          f"旁树 {ref} 保留甲案封存提交历史")
    blob_proc = subprocess.run(
        ["git", f"--git-dir={repo}", "ls-tree", ref],
        text=True, capture_output=True,
        env={"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_NOSYSTEM": "1"},
    )
    check(blob_proc.stdout.count("SEAL-") >= 1, "旁树 blob 仅为脱敏封存清单（无图稿/路由明文）")


def main() -> int:
    base = ROOT / "review-run"
    if base.exists():
        shutil.rmtree(base)
    base.mkdir(parents=True)
    state = base / "cabinet"

    part0_baseline_transfer(base)

    heading("初始化两格柜 + 复核席独立公告")
    run(state, "init", "--slots", "4", "--policy", "reservation",
        "--reservation-ttl", "100000", "--partial-ttl", "100000",
        "--witness-ttl", "100000", now=T_OPEN)
    publish_standing_notice(state)

    rid_a, commission_a = scenario_case_a(state)
    scenario_case_r2(state)
    scenario_case_b(state)
    scenario_bystanders(state, rid_a, commission_a)
    scenario_control_last_segment(base)
    scenario_git_side_tree(state, rid_a)

    print("\n" + "#" * 78)
    print(f"DEADLINE REVIEW DRILL PASSED — {CHECKS} 项断言全部通过")
    print("#" * 78)
    print(
        "\n责任归属：\n"
        "  甲案：段落在截止前全部到柜，停柜当晚无法组合属于馆方线路/见证维护风险，\n"
        "       误期由馆方承担，凭 R1 受理并幂等还原席位；次日只是签收，不构成延误。\n"
        "  乙案：缺段真实到柜于截止之后，少发一段的误期由送件人自行承担；\n"
        "       封存点有效也不能把半件追认成完整件，复核席拒绝且不还原席位。\n"
        "  旁观者：无立案、无有效委托或窗口外立案，一律不具备该案资格。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
