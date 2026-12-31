from decimal import Decimal

from ats_onebss.models import Member, ProjectRoute, ProjectRule, ServiceRule, SheetBalance, Ticket
from ats_onebss.planner import plan_assignments
from ats_onebss.rules import member_score_key
from ats_onebss.text import assignment_cohort_key


def test_sheet_ratios_override_point_order_and_plan_one_ticket():
    rule = ServiceRule(3, "Fiber", Decimal(17), "", (
        Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")))
    balance = SheetBalance({"An": Decimal(5), "Bình": Decimal(100)}, {
        member_score_key("Nhóm 1", "An"): Decimal("2.0"),
        member_score_key("Nhóm 1", "Bình"): Decimal("0.6")})
    result = plan_assignments([Ticket("A", "1", "Fiber"), Ticket("B", "2", "Fiber")], [rule], initial_scores=balance)
    assert len(result) == 1 and result[0].assignees == ("Bình",)


def test_ticket_rule_errors_are_reported_and_eligible_tickets_continue():
    bad_balance = ServiceRule(8, "Fiber", Decimal(30), "", (
        Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")))
    good_rule = ServiceRule(9, "Metronet", Decimal(10), "", (
        Member("Minh", "Nhóm 1", "Chính"), Member("Hà", "Nhóm 1", "Chính")))
    balance = SheetBalance({}, {
        member_score_key("Nhóm 1", "An"): Decimal("0.8"),
        member_score_key("Nhóm 1", "Minh"): Decimal("0.5"),
        member_score_key("Nhóm 1", "Hà"): Decimal("1.0"),
    })
    missing_rule = Ticket("GD1", "TB1", "Dịch vụ chưa cấu hình")
    missing_ratio = Ticket("GD2", "TB2", "Fiber")
    eligible = Ticket("GD3", "TB3", "Metronet")
    skipped = {}

    result = plan_assignments(
        [missing_rule, missing_ratio, eligible], [bad_balance, good_rule], balance,
        skipped_reasons=skipped,
    )

    assert [(item.ticket.key, item.assignees) for item in result] == [(eligible.key, ("Minh",))]
    assert "Không tìm thấy quy tắc" in skipped[missing_rule.key]
    assert "Không có tỷ lệ dòng 5" in skipped[missing_ratio.key]
    assert len(skipped) == 2


def test_sheet_ratio_is_adjusted_for_attendance_and_uses_group_specific_value():
    rule = ServiceRule(3, "Fiber", Decimal(17), "", (
        Member("Lê Đức Tuấn", "Nhóm 1", "Chính"), Member("An", "Nhóm 1", "Chính")))
    balance = SheetBalance({}, {
        member_score_key("Nhóm 1", "Lê Đức Tuấn"): Decimal("0.75"),
        member_score_key("Nhóm 2", "Lê Đức Tuấn"): Decimal("0.1"),
        member_score_key("Nhóm 1", "An"): Decimal("0.8")})
    result = plan_assignments([Ticket("A", "1", "Fiber")], [rule], initial_scores=balance, member_target_ratios={"Lê Đức Tuấn": Decimal("0.9")})
    assert result[0].assignees == ("An",)


def test_percentage_service_keeps_its_own_routing_with_sheet_balance():
    rule = ServiceRule(3, "SIP", Decimal(17), "", (
        Member("An", "Nhóm 1", "Chính", Decimal("0.3")),
        Member("Bình", "Nhóm 1", "Chính", Decimal("0.6")),
        Member("Chi", "Nhóm 1", "Chính", Decimal("0.1"))), sheet_service="SIP")
    balance = SheetBalance({}, {
        member_score_key("Nhóm 1", "An"): Decimal("0.01"),
        member_score_key("Nhóm 1", "Bình"): Decimal("9"),
        member_score_key("Nhóm 1", "Chi"): Decimal("9")})
    owners = {"g1|t1": "An", "g2|t2": "Bình", "g3|t3": "Bình", "g4|t4": "Chi", "g5|t5": "An"}
    result = plan_assignments([Ticket("NEW", "TB", "SIP")], [rule], initial_scores=balance, service_assignments={"SIP": owners})
    assert result[0].assignees == ("Bình",)


def test_sms_brandname_prepaid_order_always_goes_to_le_duc_tuan_without_vip():
    rule = ServiceRule(
        34, "SMS Brandname", Decimal("25"), "",
        (
            Member("Lê Đức Tuấn", "Nhóm 2", "Chính"),
            Member("An", "Nhóm 2", "Chính"),
        ),
    )
    ticket = Ticket(
        "GD-SMS-PREPAID", "TB-SMS-PREPAID", "SMS Brandname",
        service_type="SMS Brandname",
        installation_type="Tạo đơn hàng trả trước",
        vip_status="",
    )

    result = plan_assignments(
        [ticket], [rule], preferred_assignees={ticket.key: ("An",)},
    )

    assert result[0].assignees == ("Lê Đức Tuấn",)


def test_sms_brandname_prepaid_is_skipped_if_fixed_owner_is_excluded():
    rule = ServiceRule(
        34, "SMS Brandname", Decimal("25"), "",
        (Member("Lê Đức Tuấn", "Nhóm 2", "Chính"),),
    )
    ticket = Ticket(
        "GD-SMS-LEAVE", "TB-SMS-LEAVE", "SMS Brandname",
        service_type="SMS Brandname",
        installation_type="Tạo đơn hàng trả trước",
    )
    skipped = {}

    result = plan_assignments(
        [ticket], [rule], excluded_members=("Lê Đức Tuấn",),
        skipped_reasons=skipped,
    )

    assert result == []
    assert "Lê Đức Tuấn" in skipped[ticket.key]


def test_dual_group_employee_is_balanced_against_current_service_group():
    group_1 = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("Lê Đức Tuấn", "Nhóm 1", "Chính"),
            Member("An", "Nhóm 1", "Chính"),
        ),
    )
    group_2 = ServiceRule(
        4, "SMS Brandname", Decimal("20"), "",
        (
            Member("Lê Đức Tuấn", "Nhóm 2", "Chính"),
            Member("Bình", "Nhóm 2", "Chính"),
        ),
    )
    scores = {
        member_score_key("Nhóm 1", "Lê Đức Tuấn"): Decimal("100"),
        "An": Decimal("0"),
        member_score_key("Nhóm 2", "Lê Đức Tuấn"): Decimal("0"),
        "Bình": Decimal("100"),
    }
    result = plan_assignments(
        [
            Ticket("GD1", "TB1", "Fiber", "Fiber"),
            Ticket("GD2", "TB2", "SMS Brandname", "SMS Brandname"),
        ],
        [group_1, group_2],
        initial_scores=scores,
    )

    assigned = {item.ticket.service: item.assignees for item in result}
    assert assigned["Fiber"] == ("An",)
    assert assigned["SMS Brandname"] == ("Lê Đức Tuấn",)


def test_mega_lt_connection_reference_keeps_linked_customer_tickets_together():
    rule = ServiceRule(
        3, "MegaWan LT", Decimal("2"), "",
        (Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")),
        service_group="Mega LT",
    )
    tickets = [
        Ticket(
            "GD-1", "mwk0012u9", "MegaWan LT", "MegaWan LT",
            customer_name="Công ty FPT", connection_reference="mwk0012tz",
        ),
        Ticket("GD-2", "mwk0012tz", "MegaWan LT", "MegaWan LT", customer_name="Công ty FPT"),
    ]

    assignments = plan_assignments(tickets, [rule])

    assert len(assignments) == 2
    assert assignments[0].assignees == assignments[1].assignees
    assert assignments[0].cohort_key == assignments[1].cohort_key


def test_mega_connection_reference_does_not_pair_different_customers_or_groups():
    mega_lt = ServiceRule(
        3, "MegaWan LT", Decimal("2"), "",
        (Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")),
        service_group="Mega LT",
    )
    mega_nt = ServiceRule(
        4, "MegaWan NT", Decimal("2"), "",
        (Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")),
        service_group="Mega NT",
    )
    tickets = [
        Ticket("GD-1", "TB-A", "MegaWan LT", "MegaWan LT", customer_name="KH A", connection_reference="TB-B"),
        Ticket("GD-2", "TB-B", "MegaWan LT", "MegaWan LT", customer_name="KH B"),
        Ticket("GD-3", "TB-C", "MegaWan NT", "MegaWan NT", customer_name="KH A"),
    ]

    assignments = plan_assignments(tickets, [mega_lt, mega_nt])

    assert len(assignments) == 3
    assert all(not item.cohort_key.startswith("connection-pair") for item in assignments)


def test_balances_points_and_splits_between_groups():
    rule = ServiceRule(
        3,
        "Fiber",
        Decimal("10"),
        "",
        (
            Member("An", "Nhóm 1", "Chính"),
            Member("Bình", "Nhóm 1", "Chính"),
            Member("Hoa", "Nhóm 2", "Chính"),
        ),
    )
    tickets = [Ticket(f"GD{i}", f"TB{i}", "Fiber", "Fiber") for i in range(2)]
    result = plan_assignments(tickets, [rule])
    assert result[0].assignees == ("An", "Hoa")
    assert result[1].assignees == ("Bình", "Hoa")
    assert result[0].points_per_person == Decimal("5")


def test_uses_existing_score_and_skips_completed():
    rule = ServiceRule(
        3,
        "Fiber",
        Decimal("17"),
        "",
        (Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")),
    )
    old = Ticket("GD0", "TB0", "Fiber", "Fiber")
    new = Ticket("GD1", "TB1", "Fiber", "Fiber")
    result = plan_assignments(
        [old, new], [rule], {"An": Decimal("20"), "Bình": Decimal("1")}, {old.key}
    )
    assert len(result) == 1
    assert result[0].assignees == ("Bình",)


def test_propagates_google_sheet_service():
    rule = ServiceRule(
        3, "ISDN 30B+D cáp đồng", Decimal("17"), "",
        (Member("An", "Nhóm 1", "Chính"),), "B-FONE",
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "ISDN 30B+D cáp đồng")], [rule]
    )
    assert result[0].sheet_service == "B-FONE"


def test_project_rule_overrides_service_members_and_is_recorded():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("An", "Nhóm 1", "Chính"),
            Member("Nguyễn Hoàng Dương", "Nhóm 1", "Phụ"),
        ),
    )
    project = ProjectRule(
        name="Đài THVN",
        contains="Đài THVN",
        match_fields=("subscriber_name",),
        priority=100,
        fixed_assignee="Nguyễn Hoàng Dương",
    )
    ticket = Ticket(
        "GD1", "TB1", "Fiber", subscriber_name="Đài THVN - Trung tâm kỹ thuật"
    )
    result = plan_assignments([ticket], [rule], project_rules=[project])
    assert result[0].assignees == ("Nguyễn Hoàng Dương",)
    assert result[0].project_name == "Đài THVN"


def test_non_project_customer_route_assigns_by_group_without_project_annotation():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (Member("Đào Anh Vũ", "Nhóm 1", "Chính"),),
        service_group="Mega LT",
    )
    special_route = ProjectRule(
        name="Quy tắc Chứng Khoán",
        contains="Chứng Khoán",
        match_fields=("customer_name",),
        priority=90,
        route_field="labor_address",
        routes=(ProjectRoute("Đào Anh Vũ", ("Hà Nội",)),),
        required_service_groups=("Mega LT", "Mega NT"),
        is_project=False,
    )
    ticket = Ticket(
        "GD-CK", "TB-CK", "Fiber",
        customer_name="Công ty Chứng Khoán ABC",
        labor_address="Điểm lắp đặt tại Hà Nội",
    )

    result = plan_assignments([ticket], [rule], project_rules=[special_route])

    assert result[0].assignees == ("Đào Anh Vũ",)
    assert result[0].project_name == ""


def test_manual_assignee_overrides_project_rules_and_leave_exclusion_for_one_ticket():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (Member("Nguyễn Duy Thành", "Nhóm 1", "Chính"),
         Member("Lê Đức Vinh", "Nhóm 1", "Chính")),
    )
    project = ProjectRule(
        name="Dự án X", contains="Dự án X", match_fields=("customer_name",),
        priority=90, fixed_assignee="Nguyễn Duy Thành",
    )
    ticket = Ticket("GD1", "TB1", "Fiber", customer_name="Dự án X")

    result = plan_assignments(
        [ticket], [rule], project_rules=[project],
        excluded_members=("Nguyễn Duy Thành",),
        manual_assignees={ticket.key: "Lê Đức Vinh"},
    )

    assert result[0].assignees == ("Lê Đức Vinh",)
    assert result[0].project_name == "Dự án X"
    assert result[0].manual_override is True


def test_manual_assignee_bypasses_stale_sheet_cohort_owner():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (Member("Đặng Văn Minh", "Nhóm 1", "Chính"),),
    )
    ticket = Ticket(
        "VNP-LD/00081137", "fbr00sqnu", "Fiber",
        customer_name="CÔNG TY TNHH MỘT THÀNH VIÊN VIỄN THÔNG QUỐC TẾ FPT",
        labor_address="Tầng 1 TTTM Victory, 392, Phố Lý Bôn, Phường Trần Hưng Đạo, Tỉnh Hưng Yên",
    )
    skipped = {}

    result = plan_assignments(
        [ticket], [rule],
        preferred_assignees={ticket.key: ("Lương Tuấn Thanh",)},
        manual_assignees={ticket.key: "Đặng Văn Minh"},
        skipped_reasons=skipped,
    )

    assert len(result) == 1
    assert result[0].assignees == ("Đặng Văn Minh",)
    assert result[0].manual_override is True
    assert skipped == {}


def test_excluded_member_is_removed_from_normal_balancing():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("An", "Nhóm 1", "Chính"),
            Member("Bình", "Nhóm 1", "Phụ"),
        ),
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber")], [rule],
        use_backups=True, excluded_members=("An",),
    )
    assert result[0].assignees == ("Bình",)


def test_excluded_cohort_owner_falls_back_for_non_project_ticket():
    rule = ServiceRule(
        3, "Internet trực tiếp", Decimal("27"), "",
        (
            Member("An", "Nhóm 1", "Chính"),
            Member("Bình", "Nhóm 1", "Chính"),
        ),
    )
    ticket = Ticket(
        "GD1", "TB1", "Internet trực tiếp",
        customer_name="Khách hàng A", labor_address="1 Lê Lợi",
        labor_province="Thái Nguyên",
    )
    cohort = assignment_cohort_key(
        ticket.customer_name, ticket.labor_address, ticket.service
    )
    conflicts = {}
    result = plan_assignments(
        [ticket], [rule], excluded_members=("An",),
        cohort_assignees={cohort: "An"}, cohort_conflicts=conflicts,
    )

    assert result[0].assignees == ("Bình",)
    assert conflicts == {}


def test_same_customer_address_and_service_share_lowest_load_owner():
    rule = ServiceRule(
        3, "Internet trực tiếp", Decimal("27"), "",
        (Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")),
    )
    tickets = [
        Ticket(
            "GD1", "TB1", "Internet trực tiếp", customer_name="Khách hàng A",
            labor_address="Số 10, Lê Lợi", labor_province="Hà Nội",
        ),
        Ticket(
            "GD2", "TB2", "Internet trực tiếp", customer_name="Khách hàng A",
            labor_address="  SỐ 10,  LÊ LỢI ", labor_province="Hưng Yên",
        ),
    ]

    result = plan_assignments(
        tickets, [rule], {"An": Decimal("50"), "Bình": Decimal("0")}
    )

    assert [item.assignees for item in result] == [("Bình",), ("Bình",)]


def test_different_addresses_do_not_share_a_cohort_pin():
    rule = ServiceRule(
        3, "Internet trực tiếp", Decimal("27"), "",
        (Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")),
    )
    first = Ticket(
        "GD1", "TB1", "Internet trực tiếp", customer_name="Khách hàng A",
        labor_address="Số 10, Lê Lợi",
    )
    second = Ticket(
        "GD2", "TB2", "Internet trực tiếp", customer_name="Khách hàng A",
        labor_address="Số 20, Lê Lợi",
    )
    first_cohort = assignment_cohort_key(
        first.customer_name, first.labor_address, first.service
    )

    result = plan_assignments(
        [first, second], [rule], {"An": Decimal("100"), "Bình": Decimal("0")},
        cohort_assignees={first_cohort: "An"},
    )

    assert [item.assignees for item in result] == [("An",), ("Bình",)]


def test_cohort_pin_uses_canonical_service_saved_to_sheet_after_restart():
    rule = ServiceRule(
        3, "Megawan quang FE", Decimal("17"), "",
        (Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")),
        sheet_service="Megawan NT",
    )
    tickets = [
        Ticket(
            "GD1", "TB1", "Megawan quang FE", "Megawan quang FE",
            customer_name="Công ty A", labor_address="Số 1, Hà Nội",
        ),
        Ticket(
            "GD2", "TB2", "Megawan quang FE", "Megawan quang FE",
            customer_name="Công ty A", labor_address="Số 1, Hà Nội",
        ),
    ]
    saved_key = assignment_cohort_key(
        "Công ty A", "Số 1, Hà Nội", "Megawan NT"
    )

    result = plan_assignments(
        tickets, [rule], {"An": Decimal("100"), "Bình": Decimal("0")},
        cohort_assignees={saved_key: "An"},
    )

    assert [item.assignees for item in result] == [("An",), ("An",)]
    assert all(item.cohort_key == saved_key for item in result)


def test_excluded_project_owner_leaves_ticket_unassigned():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("An", "Nhóm 1", "Chính"),
            Member("Bình", "Nhóm 1", "Phụ"),
        ),
    )
    project = ProjectRule(
        name="Dự án cố định",
        contains="Khách hàng A",
        match_fields=("customer_name",),
        priority=100,
        fixed_assignee="An",
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber", customer_name="Khách hàng A")],
        [rule], project_rules=[project], excluded_members=("An",),
    )
    assert result == []


def test_excluded_google_sheet_owner_leaves_returned_ticket_unassigned():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("An", "Nhóm 1", "Chính"),
            Member("Bình", "Nhóm 1", "Phụ"),
        ),
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber")], [rule],
        preferred_assignees={"gd1|tb1": ("An",)},
        excluded_members=("An",),
    )
    assert result == []


def test_larger_tickets_are_planned_first_for_tighter_balance():
    members = (
        Member("An", "Nhóm 1", "Chính"),
        Member("Bình", "Nhóm 1", "Chính"),
    )
    small = ServiceRule(3, "Nhỏ", Decimal("10"), "", members)
    large = ServiceRule(4, "Lớn", Decimal("30"), "", members)
    tickets = [Ticket("GD1", "TB1", "Nhỏ"), Ticket("GD2", "TB2", "Lớn")]
    result = plan_assignments(tickets, [small, large])
    assert [item.points for item in result] == [Decimal("30"), Decimal("10")]
    assert result[0].assignees != result[1].assignees


def test_google_sheet_assignee_overrides_balancing_and_project_rule():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("An", "Nhóm 1", "Chính"),
            Member("Bình", "Nhóm 1", "Chính"),
        ),
    )
    project = ProjectRule(
        name="Dự án cố định",
        contains="Khách hàng A",
        match_fields=("customer_name",),
        priority=100,
        fixed_assignee="An",
    )
    ticket = Ticket(
        "GD1", "TB1", "Fiber", customer_name="Khách hàng A"
    )
    result = plan_assignments(
        [ticket], [rule], {"An": Decimal(0), "Bình": Decimal(100)},
        project_rules=[project],
        preferred_assignees={"gd1|tb1": ("Bình",)},
    )
    assert result[0].assignees == ("Bình",)
    assert result[0].sheet_existing is True


def test_google_sheet_assignee_is_canonicalized_from_excel_member_name():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (Member("Đặng Văn Minh", "Nhóm 1", "Chính"),),
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber")], [rule],
        preferred_assignees={"gd1|tb1": ("Đăng Văn Minh",)},
    )
    assert result[0].assignees == ("Đặng Văn Minh",)
    assert result[0].sheet_existing is True


def test_previous_month_sheet_assignee_is_kept_and_marked_as_reassignment():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (Member("An", "Nhóm 1", "Chính"),),
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber")], [rule],
        preferred_assignees={"gd1|tb1": ("An",)},
        sheet_existing_keys=set(),
    )

    assert result[0].assignees == ("An",)
    assert result[0].sheet_existing is True
    assert result[0].project_name == ""


def test_google_sheet_repeat_does_not_change_balance_score():
    rule = ServiceRule(
        3, "Fiber", Decimal("10"), "",
        (
            Member("An", "Nhóm 1", "Chính"),
            Member("Bình", "Nhóm 1", "Chính"),
        ),
    )
    repeated = Ticket("GD1", "TB1", "Fiber")
    fresh = Ticket("GD2", "TB2", "Fiber")
    result = plan_assignments(
        [repeated, fresh], [rule],
        preferred_assignees={"gd1|tb1": ("An",)},
    )
    fresh_assignment = next(item for item in result if item.ticket.key == fresh.key)
    assert fresh_assignment.assignees == ("An",)


def test_no_sheet_rule_ignores_historical_sheet_row_and_has_zero_points():
    rule = ServiceRule(
        3,
        "Thoại quốc tế",
        Decimal("99"),
        "Không tính điểm, không đưa vào danh sách (Vẫn phân phiếu)",
        (Member("Trần Mạnh Cường", "Điều phối", "Chính"),),
        "Thoại quốc tế",
        count_points=False,
        write_to_sheet=False,
    )
    result = plan_assignments(
        [Ticket(
            "GD1", "TB1", "Thoại quốc tế",
            customer_name="Khách hàng dự án",
        )],
        [rule],
        project_rules=[ProjectRule(
            name="Dự án trùng tên khách hàng",
            contains="Khách hàng dự án",
            match_fields=("customer_name",),
            priority=100,
            fixed_assignee="Người dự án",
        )],
        preferred_assignees={"gd1|tb1": ("Người ghi nhầm",)},
    )

    assert result[0].assignees == ("Trần Mạnh Cường",)
    assert result[0].points == Decimal("0")
    assert result[0].sheet_existing is False
    assert result[0].write_to_sheet is False


def test_primary_and_backup_are_balanced_together_by_points():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("Người chính", "Nhóm 1", "Chính"),
            Member("Người phụ", "Nhóm 1", "Phụ"),
        ),
        "Fiber",
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber")], [rule],
        initial_scores={"Người chính": Decimal("100"), "Người phụ": Decimal("20")},
        use_backups=True,
    )
    assert result[0].assignees == ("Người phụ",)


def test_member_target_ratio_allows_configured_person_more_points():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("Người 110", "Nhóm 1", "Chính"),
            Member("Người 100", "Nhóm 1", "Phụ"),
        ),
        "Fiber",
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber")],
        [rule],
        initial_scores={
            "Người 110": Decimal("105"),
            "Người 100": Decimal("100"),
        },
        use_backups=True,
        member_target_ratios={"Người 110": Decimal("1.10")},
    )
    assert result[0].assignees == ("Người 110",)


def test_percentage_rule_assigns_one_person_across_both_groups_by_month_ratio():
    weighted = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("Ứng viên nhóm 1", "Nhóm 1", "Chính", Decimal("0.9")),
            Member("Ứng viên nhóm 2", "Nhóm 2", "Chính", Decimal("0.1")),
        ),
    )
    cohort_members = ServiceRule(
        4, "Khác", Decimal("17"), "",
        (
            Member("Ứng viên nhóm 1", "Nhóm 1", "Chính"),
            Member("Đồng đội nhóm 1", "Nhóm 1", "Chính"),
            Member("Ứng viên nhóm 2", "Nhóm 2", "Chính"),
            Member("Đồng đội nhóm 2", "Nhóm 2", "Chính"),
        ),
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber")],
        [weighted, cohort_members],
        initial_scores={
            "Ứng viên nhóm 1": Decimal("150"),
            "Đồng đội nhóm 1": Decimal("50"),
            "Ứng viên nhóm 2": Decimal("80"),
            "Đồng đội nhóm 2": Decimal("120"),
        },
    )

    assert result[0].assignees == ("Ứng viên nhóm 2",)


def test_percentage_rule_uses_share_only_to_break_equal_month_ratio():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("Tỷ trọng cao", "Nhóm 1", "Chính", Decimal("0.7")),
            Member("Tỷ trọng thấp", "Nhóm 2", "Chính", Decimal("0.3")),
        ),
    )
    result = plan_assignments([Ticket("GD1", "TB1", "Fiber")], [rule])

    assert result[0].assignees == ("Tỷ trọng cao",)


def test_lower_adjusted_load_wins_across_primary_and_backup_roles():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("Chính", "Nhóm 1", "Chính"),
            Member("Phụ", "Nhóm 1", "Phụ"),
        ),
        "Fiber",
    )
    result = plan_assignments(
        [Ticket("GD1", "TB1", "Fiber")],
        [rule],
        initial_scores={
            "Chính": Decimal("50"),
            "Phụ": Decimal("100"),
        },
        use_backups=True,
    )
    assert result[0].assignees == ("Chính",)


def _voice_rule():
    return ServiceRule(
        15, "Voice Brandname", Decimal("20"), "",
        (
            Member("Lê Đức Tuấn", "Nhóm 2", "Chính"),
            Member("Đỗ Thị Thu Trang", "Nhóm 2", "Chính"),
            Member("Ngô Thùy Trang", "Nhóm 2", "Chính"),
            Member("Nguyễn Thị Thu Trang", "Nhóm 2", "Chính"),
        ),
    )


def test_returned_voice_giam_sat_overrides_google_sheet_assignee():
    ticket = Ticket(
        "V06/LD/260903/05435", "dvk0007c0", "Voice Brandname",
        vip_status="Giam sat",
    )
    result = plan_assignments(
        [ticket], [_voice_rule()],
        preferred_assignees={
            "v06/ld/260903/05435|dvk0007c0": ("Nguyễn Thị Thu Trang",),
        },
    )
    assert result[0].assignees == ("Lê Đức Tuấn",)
    assert result[0].sheet_existing is True
    assert result[0].sheet_reassignment is False


def test_returned_voice_xu_ly_keeps_google_sheet_assignee():
    ticket = Ticket(
        "GD1", "TB1", "Voice Brandname", vip_status="Xu ly",
    )
    result = plan_assignments(
        [ticket], [_voice_rule()],
        preferred_assignees={"gd1|tb1": ("Nguyễn Thị Thu Trang",)},
    )
    assert result[0].assignees == ("Nguyễn Thị Thu Trang",)
    assert result[0].sheet_existing is True
    assert result[0].sheet_reassignment is True


def test_voice_xu_ly_replay_keeps_processing_owner_when_sheet_records_both_roles():
    from ats_onebss.browser import _sheet_assignment_index

    supervisor = "Lê Đức Tuấn"
    processor = "Ngô Thùy Trang"
    voice_rules = [
        ServiceRule(10, "Voice Brandname", Decimal(20), 'Cột VIP xử lý = "Giam sat"',
                    (Member(supervisor, "Nhóm 2", "Chính", Decimal(1)),)),
        ServiceRule(11, "Voice Brandname", Decimal(20), 'Cột VIP xử lý = "Xu ly"',
                    (Member(processor, "Nhóm 2", "Chính", Decimal("0.33")),)),
    ]
    fiber_rule = ServiceRule(12, "Fiber", Decimal(17), "",
                             (Member(supervisor, "Nhóm 1", "Chính"),))
    voice = Ticket("GD1", "TB1", "Voice Brandname", vip_status="Xu ly")
    fiber = Ticket("GD2", "TB2", "Fiber")
    for recorded_owners in [(processor, supervisor), (supervisor, processor)]:
        history = _sheet_assignment_index([("Tháng 12/2026", [
            ["22/12/2026 08:08", "GD1", "TB1", "Voice Brandname", owner]
            for owner in recorded_owners
        ])])
        skipped = {}
        plan = plan_assignments(
            [voice, fiber], [*voice_rules, fiber_rule], SheetBalance({}, {}),
            preferred_assignees=history, skipped_reasons=skipped,
            max_sheet_balance_assignments=2,
        )
        assert [item.assignees for item in plan] == [(processor,), (supervisor,)]
        assert plan[0].sheet_existing and plan[0].sheet_reassignment
        assert not skipped


def test_unknown_voice_vip_with_sheet_history_is_reported_as_skipped():
    ticket = Ticket("GD1", "TB1", "Voice Brandname", vip_status="")
    voice_rules = [
        ServiceRule(
            10, "Voice Brandname", Decimal("20"),
            'Cột VIP xử lý = "Giam sat"',
            (Member("Lê Đức Tuấn", "Nhóm 2", "Chính"),),
        ),
        ServiceRule(
            11, "Voice Brandname", Decimal("20"),
            'Cột VIP xử lý = "Xu ly"',
            (Member("Đỗ Thị Thu Trang", "Nhóm 2", "Chính"),),
        ),
    ]
    skipped = {}
    result = plan_assignments(
        [ticket], voice_rules,
        preferred_assignees={"gd1|tb1": ("Lê Đức Tuấn",)},
        skipped_reasons=skipped,
    )
    assert result == []
    assert skipped == {
        "GD1|TB1": "Voice Brandname không xác định được VIP xử lý (giá trị hiện tại: '')"
    }


def test_returned_voice_giam_sat_from_le_duc_tuan_marks_reassignment():
    ticket = Ticket("GD1", "TB1", "Voice Brandname", vip_status="Giam sat")
    result = plan_assignments(
        [ticket], [_voice_rule()],
        preferred_assignees={"gd1|tb1": ("Lê Đức Tuấn",)},
    )
    assert result[0].assignees == ("Lê Đức Tuấn",)
    assert result[0].sheet_existing is True
    assert result[0].sheet_reassignment is True


def test_returned_voice_xu_ly_from_le_duc_tuan_does_not_mark_reassignment():
    ticket = Ticket("GD1", "TB1", "Voice Brandname", vip_status="Xu ly")
    result = plan_assignments(
        [ticket], [_voice_rule()],
        preferred_assignees={"gd1|tb1": ("Lê Đức Tuấn",)},
    )
    assert result[0].assignees[0] in {
        "Đỗ Thị Thu Trang", "Ngô Thùy Trang", "Nguyễn Thị Thu Trang",
    }
    assert result[0].sheet_existing is True
    assert result[0].sheet_reassignment is False


def test_returned_voice_xu_ly_from_supervision_owner_ignores_cohort_pin():
    ticket = Ticket(
        "GD1", "TB1", "Voice Brandname", vip_status="Xu ly",
        customer_name="Khách hàng A", labor_address="Số 1, Lê Lợi",
    )
    result = plan_assignments(
        [ticket], [_voice_rule()],
        preferred_assignees={"gd1|tb1": ("Lê Đức Tuấn",)},
    )
    assert result[0].assignees[0] in {
        "Đỗ Thị Thu Trang", "Ngô Thùy Trang", "Nguyễn Thị Thu Trang",
    }
    assert not result[0].cohort_key


def test_percentage_services_use_excel_shares_and_do_not_pin_customer_cohorts():
    rule = ServiceRule(
        3, "SIP vendor name", Decimal("25"), "",
        (
            Member("Dương", "Nhóm 1", "Chính", Decimal("0.7")),
            Member("Hằng", "Nhóm 1", "Chính", Decimal("0.3")),
        ),
        sheet_service="SIP",
    )
    tickets = [
        Ticket(
            f"GD{i}", f"TB{i}", rule.service, customer_name="Cùng khách",
            labor_address="Cùng địa chỉ",
        )
        for i in range(10)
    ]

    result = plan_assignments(tickets, [rule])

    assert sum(item.assignees == ("Dương",) for item in result) == 7
    assert sum(item.assignees == ("Hằng",) for item in result) == 3
    assert all(item.cohort_key == "" for item in result)


def test_percentage_services_continue_monthly_share_from_sheet_history():
    rule = ServiceRule(
        3, "MegaWan vendor name", Decimal("17"), "",
        (
            Member("Dương", "Nhóm 1", "Chính", Decimal("0.7")),
            Member("Hằng", "Nhóm 1", "Chính", Decimal("0.3")),
        ),
        sheet_service="SIP",
    )
    history = {
        **{f"history-{index}": "Dương" for index in range(7)},
        **{f"history-{index + 7}": "Hằng" for index in range(3)},
    }
    result = plan_assignments(
        [Ticket(f"GD{i}", f"TB{i}", rule.service) for i in range(10)],
        [rule], service_assignments={"SIP": history},
    )

    assert sum(item.assignees == ("Dương",) for item in result) == 7
    assert sum(item.assignees == ("Hằng",) for item in result) == 3


def test_percentage_routing_does_not_change_other_services():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (
            Member("Dương", "Nhóm 1", "Chính", Decimal("0.7")),
            Member("Hằng", "Nhóm 1", "Chính", Decimal("0.3")),
        ),
    )
    tickets = [
        Ticket(
            f"GD{i}", f"TB{i}", "Fiber", customer_name="Cùng khách",
            labor_address="Cùng địa chỉ",
        )
        for i in range(4)
    ]
    result = plan_assignments(tickets, [rule])

    assert len({item.assignees for item in result}) == 1
    assert all(item.cohort_key for item in result)


def test_stale_sheet_cohort_owner_is_skipped_without_stopping_other_tickets():
    rule = ServiceRule(
        3, "Fiber", Decimal("17"), "",
        (Member("An", "Nhóm 1", "Chính"), Member("Bình", "Nhóm 1", "Chính")),
    )
    conflict = Ticket(
        "GD1", "TB1", "Fiber", customer_name="Khách hàng A",
        labor_address="1 Lê Lợi",
    )
    independent = Ticket("GD2", "TB2", "Fiber")
    skipped = {}

    result = plan_assignments(
        [conflict, independent], [rule],
        preferred_assignees={"gd1|tb1": ("Lương Tuấn Thanh",)},
        skipped_reasons=skipped,
    )

    assert [item.ticket.key for item in result] == [independent.key]
    assert "Lương Tuấn Thanh" in skipped[conflict.key]
    assert "workbook" in skipped[conflict.key]


def test_multi_assignee_project_uses_sheet_ratios_from_actual_member_group():
    fiber = ServiceRule(
        3, "Fiber", Decimal(17), "",
        (Member("Đào Anh Vũ", "Nhóm 1", "Chính"),),
        service_group="Fiber",
    )
    other = ServiceRule(
        4, "Mega NT", Decimal(17), "",
        (Member("Vũ Thế Ninh", "Nhóm 1", "Chính"),),
    )
    project = ProjectRule(
        name="Dự án TPB_FTI",
        contains="TP Bank",
        match_fields=("customer_name",),
        priority=95,
        route_field="labor_address",
        routes=(ProjectRoute(locations=("Hà Nội",), assignees=("Vũ Thế Ninh", "Đào Anh Vũ")),),
        required_service_groups=("Fiber",),
    )
    ticket = Ticket(
        "GD-TPB", "TB-TPB", "Fiber",
        customer_name="TP Bank", labor_address="Hà Nội",
    )
    balance = SheetBalance({}, {
        member_score_key("Nhóm 1", "Vũ Thế Ninh"): Decimal("0.8"),
        member_score_key("Nhóm 1", "Đào Anh Vũ"): Decimal("1.2"),
    })

    result = plan_assignments(
        [ticket], [fiber, other], initial_scores=balance, project_rules=[project],
    )

    assert result[0].assignees == ("Vũ Thế Ninh",)
    assert result[0].project_name == "Dự án TPB_FTI"


def test_project_rotation_survives_replanning_and_skips_leave(tmp_path):
    from pathlib import Path

    from ats_onebss.ledger import Ledger
    from ats_onebss.rules import load_project_rules

    projects = load_project_rules(Path(__file__).parents[1] / "project_rules.toml")
    tpb = next(project for project in projects if project.name == "Dự án TPB_FTI")
    order = next(route.assignees for route in tpb.routes if route.rotation_key)
    rule = ServiceRule(3, "Fiber", Decimal(17), "", tuple(
        Member(name, "Nhóm 1", "Chính") for name in order
    ), service_group="Fiber")
    ledger = Ledger(tmp_path / "ledger.db")
    assigned = []
    for index in range(12):
        ticket = Ticket(
            str(index), str(index), "Fiber", customer_name=tpb.contains,
            labor_address="Cùng một địa chỉ tại Hà Nội",
        )
        result = plan_assignments(
            [ticket], [rule], initial_scores=SheetBalance({}, {}),
            project_rules=projects, cohort_assignees={},
            excluded_members=(order[1],),
            project_rotation_owners=Ledger(ledger.path, initialize=False).project_rotation_owners(),
        )
        (assignment,) = result
        assert not assignment.cohort_key
        before = ledger.project_rotation_owners()
        saved = ledger.stage(assignment)
        assert ledger.project_rotation_owners() == before
        ledger.mark(saved, "onebss_saved")
        assigned.extend(assignment.assignees)
    expected = (order[0], *order[2:])
    assert assigned == list((*expected, *expected[:3]))
