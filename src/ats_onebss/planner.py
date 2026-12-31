from __future__ import annotations

from decimal import Decimal
import re

from .models import Assignment, ProjectRule, ServiceRule, SheetBalance, Ticket
from .rules import (
    RuleError,
    canonical_member_name,
    eligible_members,
    member_group,
    member_score_key,
    match_project_rule,
    match_rule,
    voice_brandname_mode,
)
from .text import assignment_cohort_key, normalize, ticket_identity, unaccent
from .ticket_region import sheet_count_status


def _manual_assignee_bypasses_cohort_history(
    ticket: Ticket, manual_assignees: dict[str, str],
) -> bool:
    """Manual routing must not be rejected by a stale Sheet cohort owner."""
    return bool(manual_assignees.get(ticket.key))


def plan_assignments(
    tickets: list[Ticket],
    rules: list[ServiceRule],
    initial_scores: dict[str, Decimal] | None = None,
    completed_keys: set[str] | None = None,
    use_backups: bool = False,
    project_rules: list[ProjectRule] | None = None,
    preferred_assignees: dict[str, tuple[str, ...]] | None = None,
    sheet_existing_keys: set[str] | None = None,
    member_target_ratios: dict[str, Decimal] | None = None,
    excluded_members: tuple[str, ...] = (),
    cohort_assignees: dict[str, str] | None = None,
    cohort_conflicts: dict[str, str] | None = None,
    manual_assignees: dict[str, str] | None = None,
    service_assignments: dict[str, dict[str, str]] | None = None,
    skipped_reasons: dict[str, str] | None = None,
    max_sheet_balance_assignments: int = 1,
    project_rotation_owners: dict[str, str] | None = None,
) -> list[Assignment]:
    scores = {
        normalize(name): Decimal(str(value))
        for name, value in (initial_scores or {}).items()
    }
    target_ratios = {
        normalize(name): Decimal(str(value))
        for name, value in (member_target_ratios or {}).items()
    }
    sheet_ratios = initial_scores.ratios if isinstance(initial_scores, SheetBalance) else None
    if any(value <= 0 for value in target_ratios.values()):
        raise ValueError("Hệ số mục tiêu của nhân sự phải lớn hơn 0")
    excluded_names = tuple(
        canonical_member_name(rules, name) for name in excluded_members
    )
    excluded = {normalize(name) for name in excluded_names}

    member_names_by_group: dict[str, set[str]] = {}
    for rule in rules:
        for member in rule.members:
            key = normalize(member.name)
            member_names_by_group.setdefault(
                normalize(unaccent(member.group)), set()
            ).add(key)

    def score_for(name: str, group: str | None = None) -> Decimal:
        key = normalize(name)
        if group:
            group_key = member_score_key(group, name)
            if group_key in scores:
                return scores[group_key]
        return scores.get(key, Decimal(0))

    def candidate_group(name: str, rule: ServiceRule, group_hint: str = "") -> str | None:
        key = normalize(name)
        service_groups = {
            member.group for member in rule.members
            if normalize(member.name) == key
        }
        if group_hint and normalize(unaccent(group_hint)) in {
            normalize(unaccent(group)) for group in service_groups
        }:
            return group_hint
        if len(service_groups) == 1:
            return next(iter(service_groups))
        if group_hint and not service_groups:
            return group_hint
        if len(service_groups) > 1:
            raise RuleError(
                f"Nhân viên {name} xuất hiện ở nhiều nhóm trong quy tắc "
                f"dịch vụ {rule.service}"
            )
        global_groups = {
            member.group for source_rule in rules for member in source_rule.members
            if normalize(member.name) == key
        }
        if len(global_groups) == 1:
            return next(iter(global_groups))
        if len(global_groups) > 1:
            raise RuleError(
                f"Không xác định được nhóm cân bằng tải của {name} "
                f"cho dịch vụ {rule.service}"
            )
        return None

    def adjusted_load(name: str, rule: ServiceRule, group_hint: str = "") -> Decimal:
        """Compare monthly load against peers in this ticket's service group."""
        group = candidate_group(name, rule, group_hint)
        if sheet_ratios is not None:
            key = member_score_key(group, name) if group else ""
            if key not in sheet_ratios:
                raise RuleError(
                    f"Không có tỷ lệ dòng 5 trên Google Sheet cho {name} "
                    f"trong {group or 'nhóm chưa xác định'}"
                )
            return sheet_ratios[key] / target_ratios.get(normalize(name), Decimal(1))
        group_key = normalize(unaccent(group)) if group else ""
        group_names = member_names_by_group.get(group_key, set())
        average = (
            sum((score_for(person, group) for person in group_names), Decimal(0))
            / len(group_names)
            if group_names else Decimal(0)
        )
        denominator = average * target_ratios.get(normalize(name), Decimal(1))
        if denominator > 0:
            return score_for(name, group) / denominator
        return score_for(name, group) / target_ratios.get(normalize(name), Decimal(1))

    def choose_member(
        members: list[str], rule: ServiceRule,
        pick_key: tuple[str, tuple[str, ...]],
        group_hint: str = "",
    ) -> str:
        if len(members) == 1:
            return members[0]
        lowest = min(adjusted_load(name, rule, group_hint) for name in members)
        tied = [
            name for name in members
            if adjusted_load(name, rule, group_hint) == lowest
        ]
        if any(member.target_share is not None for member in rule.members):
            shares = {
                normalize(member.name): member.target_share or Decimal(0)
                for member in rule.members
            }
            largest_share = max(shares.get(normalize(name), Decimal(0)) for name in tied)
            tied = [
                name for name in tied
                if shares.get(normalize(name), Decimal(0)) == largest_share
            ]
        cursor = last_pick.get(pick_key, -1) + 1
        selected = tied[cursor % len(tied)]
        last_pick[pick_key] = cursor
        return selected

    completed = completed_keys or set()
    result: list[Assignment] = []
    rotation_owners = dict(project_rotation_owners or {})
    last_pick: dict[tuple[str, tuple[str, ...]], int] = {}
    preferred_assignees = preferred_assignees or {}
    manual_assignees = manual_assignees or {}
    service_assignments = service_assignments or {}
    percentage_services = {
        normalize(name) for name in (
            "B-FONE", "SIP", "Điện thoại cố định", "Thuê bao POTS",
            "1800-1900",
        )
    }
    service_counts: dict[str, dict[str, int]] = {}
    service_identities: dict[str, set[str]] = {}
    for service_name, owners in service_assignments.items():
        service_key = normalize(service_name)
        counts = service_counts.setdefault(service_key, {})
        identities = service_identities.setdefault(service_key, set())
        for identity, owner in owners.items():
            identities.add(identity)
            owner_key = normalize(owner)
            counts[owner_key] = counts.get(owner_key, 0) + 1

    def uses_percentage_routing(rule: ServiceRule) -> bool:
        return normalize(rule.sheet_service or rule.service) in percentage_services
    current_sheet_keys = (
        sheet_existing_keys
        if sheet_existing_keys is not None
        else set(preferred_assignees)
    )

    candidates: list[
        tuple[
            int, Decimal, Ticket, ServiceRule, str, dict[str, list[str]], bool,
            bool, str,
            str,
        ]
    ] = []
    cohort_pins = dict(cohort_assignees or {})
    cohort_conflicts = cohort_conflicts if cohort_conflicts is not None else {}
    # If an already recorded ticket from this cohort is in the current queue,
    # preserve its recorded assignee as the cohort anchor unless we already
    # have a successful assignment saved locally.
    sheet_cohort_pins: dict[str, str] = {}
    invalid_sheet_cohort_keys: set[str] = set()
    # Mega LT/NT tickets can represent two points for the same customer when
    # one ticket's Hướng kết nối names the other ticket's subscriber ID.
    # Pair only unique subscriber matches within the same customer and group.
    connection_pair_keys: dict[str, str] = {}
    eligible_for_pairing: list[tuple[Ticket, str]] = []
    for ticket in tickets:
        try:
            rule = match_rule(rules, ticket)
        except RuleError:
            continue
        group = normalize(rule.service_group)
        customer = normalize(ticket.customer_name)
        subscriber = normalize(ticket.subscriber_id)
        if group in {normalize("Mega LT"), normalize("Mega NT")} and customer and subscriber:
            eligible_for_pairing.append((ticket, group))
    paired: set[str] = set()
    for ticket, group in eligible_for_pairing:
        reference = normalize(ticket.connection_reference)
        if not reference:
            continue
        candidates_for_reference = [
            other for other, other_group in eligible_for_pairing
            if other.key != ticket.key
            and other_group == group
            and normalize(other.customer_name) == normalize(ticket.customer_name)
            and re.search(
                rf"(?<![a-z0-9]){re.escape(normalize(other.subscriber_id))}(?![a-z0-9])",
                reference,
            )
        ]
        if len(candidates_for_reference) != 1:
            continue
        other = candidates_for_reference[0]
        pair = tuple(sorted((ticket.key, other.key)))
        if ticket.key in paired or other.key in paired:
            continue
        customer_key = normalize(ticket.customer_name)
        pair_key = "\x1f".join(("connection-pair", group, customer_key, *pair))
        connection_pair_keys[ticket.key] = pair_key
        connection_pair_keys[other.key] = pair_key
        paired.update(pair)
    for ticket in tickets:
        # A per-ticket manual route supersedes Google Sheet history for this
        # ticket. Do not reject it here while trying to establish a cohort
        # pin: the historical owner may no longer exist in the workbook.
        if _manual_assignee_bypasses_cohort_history(ticket, manual_assignees):
            continue
        if (
            normalize(ticket.service_type or ticket.service)
            == normalize("SMS Brandname")
            and normalize(ticket.installation_type)
            == normalize("Tạo đơn hàng trả trước")
        ):
            # This installation type has a fixed owner, independent of VIP
            # state, project matches, Sheet history, or cohort affinity.
            continue
        try:
            seed_rule = match_rule(rules, ticket)
        except RuleError:
            seed_rule = None
        if normalize(ticket.service_type or ticket.service) == normalize(
            "Voice Brandname"
        ):
            continue
        if seed_rule is not None and uses_percentage_routing(seed_rule):
            continue
        # Cohorts must use the same canonical service written to the Sheet and
        # stored in the ledger. A workbook can map an internal OneBSS service
        # (for example, "Megawan quang FE") to a Sheet service ("Megawan NT").
        # Mixing those names made a persisted cohort pin invisible after restart.
        key = connection_pair_keys.get(ticket.key) or assignment_cohort_key(
            ticket.customer_name, ticket.labor_address,
            (seed_rule.sheet_service or seed_rule.service)
            if seed_rule is not None else (ticket.service_type or ticket.service),
        )
        prior = preferred_assignees.get(
            ticket_identity(ticket.transaction_id, ticket.subscriber_id)
        )
        if key and prior:
            try:
                canonical_owner = canonical_member_name(rules, prior[0])
            except RuleError as error:
                # A stale Sheet owner is a conflict for this ticket, not a
                # reason to abort planning for the entire queue. Keep it in
                # the unassigned report and do not let its stale owner pin
                # other tickets in the same cohort.
                if skipped_reasons is not None:
                    skipped_reasons[ticket.key] = (
                        f"Người nhận cũ trên Google Sheet ({prior[0]}) không "
                        f"khớp nhân sự đang có trong workbook: {error}"
                    )
                invalid_sheet_cohort_keys.add(key)
                sheet_cohort_pins.pop(key, None)
                continue
            if key not in invalid_sheet_cohort_keys:
                sheet_cohort_pins.setdefault(key, canonical_owner)
    # The authoritative Sheet owner for any cohort represented in this queue
    # takes precedence over the local affinity cache.
    for key in invalid_sheet_cohort_keys:
        cohort_pins.pop(key, None)
    cohort_pins.update(sheet_cohort_pins)

    for ticket in tickets:
        if ticket.key in completed or (
            skipped_reasons is not None and ticket.key in skipped_reasons
        ):
            continue
        try:
            identity = ticket_identity(ticket.transaction_id, ticket.subscriber_id)
            preferred = preferred_assignees.get(identity)
            manual_assignee = manual_assignees.get(ticket.key, "")
            sms_prepaid_route = (
                not manual_assignee
                and normalize(ticket.service_type or ticket.service)
                == normalize("SMS Brandname")
                and normalize(ticket.installation_type)
                == normalize("Tạo đơn hàng trả trước")
            )
            on_current_sheet = identity in current_sheet_keys
            # A previously assigned ticket is always written as a new "Giao lại"
            # row, even when it was already present on this month's tab. Prior-month
            # history is also a replay and must not increase this month's score.
            in_sheet_history = bool(preferred) or on_current_sheet
            try:
                rule = match_rule(rules, ticket)
            except RuleError:
                if not preferred and not manual_assignee:
                    raise
                # The authoritative Sheet is enough to route a returned ticket,
                # even if its historical service wording is no longer in Excel.
                service = ticket.service_type or ticket.service
                rule = ServiceRule(
                    0, service, Decimal(0), "", (), service, send_to_api=False
                )
            # A per-ticket manual assignment explicitly overrides service rules,
            # including Voice Brandname's VIP routing requirement. Automatic
            # tickets with unknown VIP values are filtered earlier by collect_plan.
            voice_mode = "" if manual_assignee else voice_brandname_mode(rule, ticket)
            # A service explicitly excluded from Google Sheet must not inherit an
            # old, erroneously recorded Sheet assignee. It is always routed from
            # the current Excel rule and remains absent from Sheet history.
            if not rule.write_to_sheet:
                preferred = None
            elif preferred and not manual_assignee:
                try:
                    preferred = tuple(
                        canonical_member_name(rules, assignee)
                        for assignee in preferred
                    )
                except RuleError as error:
                    if skipped_reasons is None:
                        raise
                    skipped_reasons[ticket.key] = (
                        f"Người nhận cũ trên Google Sheet ({', '.join(preferred)}) "
                        f"không khớp nhân sự đang có trong workbook: {error}"
                    )
                    continue
                if voice_mode == "xu_ly":
                    # Sheet timestamps only have minute precision. Xử lý and
                    # Giám sát can share the latest minute for the same ticket.
                    # Keep the processing history separate from the supervisor.
                    processing_history = tuple(
                        assignee for assignee in preferred
                        if normalize(assignee) != normalize("Lê Đức Tuấn")
                    )
                    preferred = processing_history or preferred
                if not sms_prepaid_route and any(
                    normalize(assignee) in excluded for assignee in preferred
                ):
                    if skipped_reasons is not None:
                        skipped_reasons[ticket.key] = (
                            f"Người nhận theo Google Sheet ({', '.join(preferred)}) đang nghỉ phép"
                        )
                    continue
            previous_assignee_is_supervision = bool(
                preferred
                and normalize(preferred[0]) == normalize("Lê Đức Tuấn")
            )
            # The current VIP state is stronger than Sheet history for supervision.
            # A returned Giam sat ticket must always go to Le Duc Tuan. Replays are
            # still appended as a new row and marked so they do not affect the score.
            # Xu ly keeps the original Sheet assignee when present.
            rotation_key = ""
            rotation_order: tuple[str, ...] = ()
            if manual_assignee:
                groups = {"Chỉ định thủ công": [manual_assignee]}
                try:
                    project = match_project_rule(
                        project_rules or [], ticket, rule.service_group
                    )
                except RuleError:
                    project = None
                project_name = project.project_name if project else ""
                sheet_existing = in_sheet_history and rule.write_to_sheet
                sheet_reassignment = sheet_existing
            elif sms_prepaid_route:
                assignee = "Lê Đức Tuấn"
                if normalize(assignee) in excluded:
                    if skipped_reasons is not None:
                        skipped_reasons[ticket.key] = (
                            "SMS Brandname loại lắp đặt 'Tạo đơn hàng trả trước' "
                            "được chỉ định cho Lê Đức Tuấn, nhưng nhân sự đang nghỉ phép"
                        )
                    continue
                group = member_group(rules, assignee, rule)
                groups = {group or "SMS Brandname trả trước": [assignee]}
                project_name = ""
                sheet_existing = in_sheet_history and rule.write_to_sheet
            elif voice_mode == "giam_sat":
                groups = eligible_members(
                    rule, ticket, use_backups, excluded_names
                )
                project_name = ""
                sheet_existing = in_sheet_history and rule.write_to_sheet
            elif voice_mode == "xu_ly" and previous_assignee_is_supervision:
                # The old owner indicates the prior ticket was Giam sat. If the
                # current ticket is Xu ly, route it to the processing pool instead
                # of retaining Lê Đức Tuấn from Sheet history.
                groups = eligible_members(
                    rule, ticket, use_backups, excluded_names
                )
                project_name = ""
                sheet_existing = in_sheet_history and rule.write_to_sheet
            elif preferred:
                groups = {
                    f"Google Sheet {index}": [assignee]
                    for index, assignee in enumerate(preferred, start=1)
                }
                try:
                    project = match_project_rule(
                        project_rules or [], ticket, rule.service_group
                    )
                except RuleError:
                    project = None
                project_name = project.project_name if project else ""
                sheet_existing = in_sheet_history
            elif voice_mode == "xu_ly":
                groups = eligible_members(
                    rule, ticket, use_backups, excluded_names
                )
                project_name = ""
                sheet_existing = False
            else:
                # Rules excluded from Sheet history (currently Thoại quốc tế) are
                # self-contained dispatch rules and must keep their Excel owner,
                # even when customer text also happens to match a named project.
                project = (
                    match_project_rule(
                        project_rules or [], ticket, rule.service_group
                    )
                    if rule.write_to_sheet else None
                )
                if project:
                    project_assignees = [
                        name for name in project.assignees
                        if normalize(name) not in excluded
                    ]
                    if not project_assignees:
                        if skipped_reasons is not None:
                            skipped_reasons[ticket.key] = (
                                f"{project.rule_name or project.project_name}: "
                                "không có nhân sự phụ trách đang nhận phiếu"
                            )
                        continue
                    group_label = (
                        f"Dự án {project.project_name}"
                        if project.is_project
                        else f"Quy tắc {project.rule_name}"
                    )
                    # A route with several candidates needs each person's actual
                    # workbook group to compare their monthly Sheet ratios.
                    group_hint = "" if len(project_assignees) > 1 else group_label
                    groups = {group_hint: project_assignees}
                    project_name = project.project_name
                    rotation_key = project.rotation_key
                    rotation_order = project.assignees
                else:
                    groups = eligible_members(
                        rule, ticket, use_backups, excluded_names
                    )
                    project_name = ""
                sheet_existing = in_sheet_history and rule.write_to_sheet
            if not manual_assignee:
                sheet_reassignment = sheet_existing
            if not manual_assignee and voice_mode in {"xu_ly", "giam_sat"}:
                # For Voice Brandname, the old mode is inferred from its saved
                # assignee: Lê Đức Tuấn means Giam sat; anyone else means Xu ly.
                # The replay marker is only meaningful when the VIP mode matches.
                if preferred:
                    previous_was_giam_sat = (
                        normalize(preferred[0]) == normalize("Lê Đức Tuấn")
                    )
                    sheet_reassignment = sheet_existing and (
                        previous_was_giam_sat == (voice_mode == "giam_sat")
                    )
                else:
                    sheet_reassignment = False
            eligible_count = sum(len(members) for members in groups.values())
            cohort_key = "" if rotation_key else connection_pair_keys.get(ticket.key) or (
                "" if manual_assignee or sms_prepaid_route
                or voice_mode in {"xu_ly", "giam_sat"}
                or uses_percentage_routing(rule) else assignment_cohort_key(
                    ticket.customer_name, ticket.labor_address,
                    rule.sheet_service or rule.service,
                )
            )
            planned_points = rule.points if rule.count_points else Decimal(0)
            project_multiplier = next(
                (item.points_multiplier for item in (project_rules or [])
                 if item.name == project_name),
                Decimal(1),
            )
            planned_points *= project_multiplier
            # Scarce/fixed work is planned first; for equal eligibility, larger
            # point values first produce a tighter greedy load balance.
            candidates.append(
                (
                    0 if sheet_existing else eligible_count,
                    -planned_points,
                    ticket,
                    rule,
                    project_name,
                    project_multiplier,
                    groups,
                    sheet_existing,
                    sheet_reassignment,
                    cohort_key,
                    manual_assignee,
                    rotation_key,
                    rotation_order,
                )
            )
        except RuleError as error:
            if skipped_reasons is None:
                raise
            skipped_reasons[ticket.key] = str(error)
            continue

    candidates.sort(key=lambda item: (item[0], item[1]))
    for (
        _count, _negative_points, ticket, rule, project_name, project_multiplier, groups,
        sheet_existing, sheet_reassignment, cohort_key, manual_assignee,
        rotation_key, rotation_order,
    ) in candidates:
        try:
            assignees: list[str] = []
            if manual_assignee:
                assignees.append(manual_assignee)
            elif rotation_key:
                previous = normalize(rotation_owners.get(rotation_key, ""))
                start = next(
                    (index + 1 for index, name in enumerate(rotation_order)
                     if normalize(name) == previous),
                    0,
                )
                selected = next(
                    name for name in (*rotation_order[start:], *rotation_order[:start])
                    if normalize(name) not in excluded
                )
                assignees.append(selected)
            elif cohort_key:
                eligible = list(dict.fromkeys(
                    name for members in groups.values() for name in members
                ))
                pinned = cohort_pins.get(cohort_key)
                if pinned:
                    selected = next(
                        (name for name in eligible if normalize(name) == normalize(pinned)),
                        None,
                    )
                    if selected is None:
                        if normalize(pinned) not in excluded or project_name:
                            cohort_conflicts[ticket.key] = pinned
                            continue
                        # For ordinary work, temporarily move this cohort to an
                        # eligible colleague when its saved owner is excluded.
                        # Project routes remain fixed and are never reassigned by
                        # this fallback. Keep the durable local pin unchanged so
                        # the original owner resumes the cohort after returning.
                        pick_key = ("cohort", tuple(normalize(name) for name in eligible))
                        selected = choose_member(
                            eligible, rule, pick_key,
                            next(iter(groups)) if len(groups) == 1 else "",
                        )
                else:
                    pick_key = ("cohort", tuple(normalize(name) for name in eligible))
                    selected = choose_member(
                        eligible, rule, pick_key,
                        next(iter(groups)) if len(groups) == 1 else "",
                    )
                assignees.append(selected)
            else:
                if uses_percentage_routing(rule) and any(
                    member.target_share is not None for member in rule.members
                ):
                    eligible = list(dict.fromkeys(
                        name for members in groups.values() for name in members
                    ))
                    shares: dict[str, Decimal] = {}
                    for member in rule.members:
                        key = normalize(member.name)
                        if member.target_share is not None:
                            shares[key] = max(
                                shares.get(key, Decimal(0)), member.target_share
                            )
                    weighted = [
                        name for name in eligible if shares.get(normalize(name), 0) > 0
                    ]
                    if not weighted:
                        weighted = eligible
                        shares = {normalize(name): Decimal(1) for name in weighted}
                    service_key = normalize(rule.sheet_service or rule.service)
                    counts = service_counts.setdefault(service_key, {})
                    lowest = min(
                        Decimal(counts.get(normalize(name), 0))
                        / shares[normalize(name)]
                        for name in weighted
                    )
                    tied = [
                        name for name in weighted
                        if Decimal(counts.get(normalize(name), 0))
                        / shares[normalize(name)] == lowest
                    ]
                    pick_key = (
                        f"percentage:{service_key}",
                        tuple(normalize(name) for name in weighted),
                    )
                    cursor = last_pick.get(pick_key, -1) + 1
                    selected = tied[cursor % len(tied)]
                    last_pick[pick_key] = cursor
                    assignees.append(selected)
                elif any(member.target_share is not None for member in rule.members):
                    candidates = list(dict.fromkeys(
                        name for members in groups.values() for name in members
                    ))
                    pick_key = ("weighted", tuple(normalize(name) for name in candidates))
                    assignees.append(choose_member(candidates, rule, pick_key))
                else:
                    for group, members in groups.items():
                        pick_key = (group, tuple(normalize(name) for name in members))
                        assignees.append(
                            choose_member(members, rule, pick_key, group)
                        )
            count_status = sheet_count_status(
                ticket.labor_address, ticket.labor_province
            )
            counted_points = (
                (rule.points * project_multiplier)
                if rule.count_points and count_status != "Không tính"
                else Decimal(0)
            )
            assignment = Assignment(
                ticket, tuple(assignees),
                counted_points, rule.row_number,
                rule.sheet_service or rule.service, project_name,
                sheet_existing=sheet_existing,
                sheet_reassignment=sheet_reassignment,
                write_to_sheet=rule.write_to_sheet,
                cohort_key=cohort_key,
                send_to_api=rule.send_to_api,
                manual_override=bool(manual_assignee),
                count_status=count_status,
                rotation_key=rotation_key,
            )
            score_keys = []
            share = assignment.points_per_person
            if not sheet_existing:
                for assignee in assignees:
                    group_hint = next(
                        (
                            group for group, group_members in groups.items()
                            if any(normalize(name) == normalize(assignee) for name in group_members)
                        ),
                        "",
                    )
                    group = candidate_group(assignee, rule, group_hint)
                    group_key = member_score_key(group, assignee) if group else ""
                    key = group_key if group_key in scores else normalize(assignee)
                    score_keys.append(key)
            if rotation_key:
                rotation_owners[rotation_key] = assignees[0]
            if cohort_key:
                cohort_pins[cohort_key] = assignees[0]
            for key in score_keys:
                scores[key] = scores.get(key, Decimal(0)) + share
            if uses_percentage_routing(rule):
                service_key = normalize(rule.sheet_service or rule.service)
                identity = ticket_identity(ticket.transaction_id, ticket.subscriber_id)
                identities = service_identities.setdefault(service_key, set())
                if identity not in identities:
                    counts = service_counts.setdefault(service_key, {})
                    for assignee in assignees:
                        key = normalize(assignee)
                        counts[key] = counts.get(key, 0) + 1
                    identities.add(identity)
            result.append(assignment)
            # The sheet may use arbitrary formulas. Re-read it after committing
            # each ticket instead of estimating how row 5 changes in a large plan.
            if sheet_ratios is not None and len(result) >= max(1, max_sheet_balance_assignments):
                break
        except RuleError as error:
            if skipped_reasons is None:
                raise
            skipped_reasons[ticket.key] = str(error)
            continue

    return result
