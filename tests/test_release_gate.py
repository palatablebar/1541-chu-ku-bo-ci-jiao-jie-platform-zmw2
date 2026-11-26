import pytest

from waveclerk.aisle_dispatch.contracts import Job, RISK_CUTOFF
from waveclerk.aisle_load.contracts import FeatureVector
from waveclerk.completion_bands.contracts import Assessment
from waveclerk.pipeline import open_fixture, preview, execute
from waveclerk.release_gate.contracts import (
    DEFAULT_REVIEW_SLOTS,
    DIRECT,
    HOLD,
    MIN_ZONE_REPLAY_SAMPLES,
    REASON_HIGH_RISK,
    REASON_LOW_RISK,
    REASON_NO_INTERVAL,
    REASON_SLOT_EXHAUSTED,
    REASON_SPARSE_ZONE,
    REASON_ZONE_CONTROL,
    REVIEW,
)
from waveclerk.release_gate.service import (
    mature_zone_samples,
    reconcile_release,
    release_fingerprint,
    sign_release,
    validate_slots,
)

TRIGGER = RISK_CUTOFF


def make_job(key, cohort='甲区', *, estimate=20.0, hits=(), lower=18.0, upper=22.0, priority=0.5):
    return Job(key=key, cohort=cohort, estimate=estimate, lower=lower, upper=upper, cost=1,
               state='已分派', reason='ABOVE_TRIGGER', summary='合成单', priority=priority,
               rule_hits=tuple(hits))


def make_assessment(job, *, lower=18.0, upper=22.0, uncertain=False):
    raw = FeatureVector(key=job.key, cohort=job.cohort, day=90,
                        values=(1.0,) * 5, factors=(), missing=(), excursions=(),
                        outcome=None, observed=True,
                        input_values=(100.0, 20.0, 6.0, 200.0, 20.0, 60.0))
    return Assessment(raw, job.estimate, lower, upper, uncertain)


def make_replay(zone, count, *, mature=True):
    rows = []
    for index in range(count):
        rows.append(FeatureVector(key=f'{zone}-R{index}', cohort=zone, day=70,
                                  values=(1.0,) * 5, factors=(), missing=(), excursions=(),
                                  outcome=30.0 if mature else None,
                                  observed=mature, input_values=(1.0,) * 6))
    return tuple(rows)


def gate(jobs, replay_by_zone, slots=DEFAULT_REVIEW_SLOTS):
    assessments = tuple(make_assessment(job, lower=job.lower, upper=job.upper) for job in jobs)
    replay = tuple(vector for zone in replay_by_zone for vector in make_replay(zone, replay_by_zone[zone]))
    return sign_release(jobs, assessments, replay, slots, TRIGGER, feature_stamp='fv-test')


def verdict_map(ledger):
    return {ticket.key: (ticket.verdict, ticket.reason) for ticket in ledger.tickets}


def test_mature_replay_counts_ignore_unobserved_and_missing_outcomes():
    vectors = make_replay('甲区', 4, mature=True) + make_replay('乙区', 2, mature=False)
    counts = mature_zone_samples(vectors)
    assert counts['甲区'] == 4 and counts['乙区'] == 0


def test_low_risk_ticket_with_interval_and_samples_is_directly_released():
    jobs = [make_job('L1', estimate=20.0, hits=('MERGE_BOTTLENECK',), priority=0.2)]
    ledger = gate(jobs, {'甲区': MIN_ZONE_REPLAY_SAMPLES}, slots=3)
    assert verdict_map(ledger) == {'L1': (DIRECT, REASON_LOW_RISK)}
    assert ledger.used_slots == 0 and ledger.by_verdict()[DIRECT] == 1


def test_missing_credible_interval_never_directly_released_even_with_free_slots():
    job = make_job('N1', estimate=20.0, lower=None, upper=None)
    assessments = (make_assessment(job, lower=None, upper=None, uncertain=True),)
    replay = make_replay('甲区', 5)
    ledger = sign_release([job], assessments, replay, 6, TRIGGER, feature_stamp='fv-test')
    verdict, reason = verdict_map(ledger)['N1']
    assert verdict == REVIEW and reason in {REASON_NO_INTERVAL, REASON_ZONE_CONTROL}
    assert all(ticket.verdict != DIRECT for ticket in ledger.tickets)


def test_sparse_zone_forces_review_and_reports_sample_count():
    jobs = [make_job('S1', estimate=20.0, priority=0.1)]
    ledger = gate(jobs, {'甲区': MIN_ZONE_REPLAY_SAMPLES - 1}, slots=4)
    ticket = ledger.tickets[0]
    assert ticket.verdict == REVIEW
    assert ticket.reason in {REASON_SPARSE_ZONE, REASON_ZONE_CONTROL}
    assert ticket.zone_samples == MIN_ZONE_REPLAY_SAMPLES - 1
    assert not ticket.zone_sufficient


def test_high_risk_ticket_consumes_slot_before_low_risk_controls():
    urgent = make_job('H1', '甲区', estimate=TRIGGER + 5, priority=0.95)
    calm = make_job('L1', '甲区', estimate=15.0, priority=0.05)
    ledger = gate([urgent, calm], {'甲区': 5}, slots=1)
    mapping = verdict_map(ledger)
    assert mapping['H1'][0] == REVIEW
    assert mapping['L1'] == (DIRECT, REASON_LOW_RISK)


def test_each_zone_keeps_one_control_review_slot_in_round_robin():
    jobs = [make_job(f'{zone}-{i}', zone, estimate=TRIGGER + 4, priority=0.5)
            for zone in ('甲区', '乙区', '丙区') for i in range(2)]
    ledger = gate(jobs, {zone: 5 for zone in ('甲区', '乙区', '丙区')}, slots=3)
    reviewed_zones = {ticket.cohort for ticket in ledger.tickets if ticket.verdict == REVIEW}
    assert reviewed_zones == {'甲区', '乙区', '丙区'}
    assert ledger.used_slots == 3


def test_exhausted_slots_hold_demanding_tickets_instead_of_releasing():
    jobs = [make_job(f'H{i}', '甲区', estimate=TRIGGER + i, priority=0.9) for i in range(4)]
    ledger = gate(jobs, {'甲区': 5}, slots=2)
    mapping = verdict_map(ledger)
    assert sum(1 for verdict, _ in mapping.values() if verdict == REVIEW) == 2
    held = {key: reason for key, (verdict, reason) in mapping.items() if verdict == HOLD}
    assert held and set(held.values()) <= {REASON_SLOT_EXHAUSTED}
    assert ledger.held == 2 and ledger.balance == 0
    # 压后单绝不能被直接放行
    assert all(verdict != DIRECT for verdict, _ in mapping.values())


def test_mandatory_review_ticket_is_held_when_only_control_slot_goes_elsewhere():
    # 甲区有一张缺区间的硬复核单；名额只够每区一张对照，乙区先轮转占用后甲区硬单压后。
    broken = make_job('B1', '甲区', estimate=15.0, lower=None, upper=None, priority=0.9)
    calm = make_job('C1', '乙区', estimate=15.0, priority=0.1)
    assessments = (make_assessment(broken, lower=None, upper=None, uncertain=True),
                   make_assessment(calm))
    replay = make_replay('甲区', 5) + make_replay('乙区', 5)
    jobs = [broken, calm]
    ledger = sign_release(jobs, assessments, replay, 2, TRIGGER, feature_stamp='fv-test')
    mapping = verdict_map(ledger)
    assert mapping['B1'][0] in {REVIEW, HOLD}
    assert mapping['B1'][1] != REASON_LOW_RISK


def test_slots_are_conserved_and_ledger_reconciles_one_to_one():
    jobs = [make_job(f'K{i}', '甲区', estimate=TRIGGER + i, priority=0.7) for i in range(3)]
    ledger = gate(jobs, {'甲区': 5}, slots=2)
    counts = ledger.by_verdict()
    assert counts[DIRECT] + counts[REVIEW] + counts[HOLD] == len(jobs)
    assert ledger.used_slots + ledger.balance == ledger.slots
    reconcile_release(ledger, jobs)


def test_reconcile_rejects_plan_with_missing_dispatch_ticket():
    jobs = [make_job('K1', '甲区', estimate=TRIGGER + 1)]
    ledger = gate(jobs, {'甲区': 5}, slots=2)
    extra = make_job('GHOST', '甲区', estimate=40.0)
    with pytest.raises(ArithmeticError, match='逐单'):
        reconcile_release(ledger, jobs + [extra])


def test_invalid_review_slots_rejected():
    for bad in (0, 61, True, 2.0, None, '3'):
        with pytest.raises(ValueError, match='复核名额'):
            validate_slots(bad)


def test_same_inputs_produce_identical_roster_and_fingerprint():
    jobs = [make_job(f'D{i}', '甲区', estimate=TRIGGER + i, priority=0.6) for i in range(4)]
    first = gate(jobs, {'甲区': 5}, slots=2)
    second = gate(list(reversed(jobs)), {'甲区': 5}, slots=2)
    assert release_fingerprint(first).stamp == release_fingerprint(second).stamp
    assert verdict_map(first) == verdict_map(second)


def test_release_reason_codes_are_registered():
    jobs = [make_job(f'R{i}', '甲区', estimate=TRIGGER + i, priority=0.6) for i in range(3)]
    ledger = gate(jobs, {'甲区': 5}, slots=1)
    allowed = {REASON_HIGH_RISK, REASON_LOW_RISK, REASON_NO_INTERVAL,
               REASON_SPARSE_ZONE, REASON_ZONE_CONTROL, REASON_SLOT_EXHAUSTED}
    assert all(ticket.reason in allowed for ticket in ledger.tickets)


def test_pipeline_release_stage_covers_only_dispatched_tickets():
    report = preview()
    dispatched = [row['key'] for row in report['rows'] if row['state'] == '已分派']
    stage = report['sections'][8]
    gate_keys = {row['单号'] for row in stage['records'] if '单号' in row}
    assert gate_keys == set(dispatched)
    for row in report['rows']:
        if row['state'] == '已分派':
            assert row['release'] is not None and row['release']['verdict'] in {DIRECT, REVIEW, HOLD}
        else:
            assert row['release'] is None


def test_late_outcomes_cannot_change_signed_release_decisions():
    dataset = open_fixture()
    before = preview()
    entries = [dict(row) for row in dataset['records']]
    # 签发之后才迟到的实绩：写入一条当班单的未来结果日，分窗会将其留在当班，不进回放。
    contact = next(row for row in entries if row['day'] == 88)
    contact['result_day'] = 99
    contact['outcome'] = 1.0
    after = execute(entries, review_slots=DEFAULT_REVIEW_SLOTS)
    assert after['feature_stamp'] == before['feature_stamp']
    before_gate = {row['单号']: (row['放行结论'], row['原因码'])
                   for row in before['sections'][8]['records'] if '单号' in row}
    after_gate = {row['单号']: (row['放行结论'], row['原因码'])
                  for row in after['sections'][8]['records'] if '单号' in row}
    assert after_gate == before_gate
    assert after['release_run_id'] == before['release_run_id']


def test_repeat_pipeline_run_keeps_roster_and_slots_consistent():
    first = preview(12, 'balanced', 4)
    second = preview(12, 'balanced', 4)
    assert first['release_run_id'] == second['release_run_id']
    assert first['release_counts'] == second['release_counts']
    assert first['sections'][8]['records'] == second['sections'][8]['records']


def test_empty_dispatch_list_produces_balanced_empty_ledger():
    ledger = sign_release((), (), (), 3, TRIGGER, feature_stamp='fv-empty')
    assert ledger.tickets == () and ledger.used_slots == 0 and ledger.held == 0
    assert ledger.balance == 3 and ledger.by_verdict() == {DIRECT: 0, REVIEW: 0, HOLD: 0}
    reconcile_release(ledger, ())


def test_zone_without_any_mature_replay_is_treated_as_insufficient():
    # 作业区在回放窗口没有任何成熟实绩（如临时接管区），区内单一律需要复核。
    jobs = [make_job('NEW1', '临时接管区', estimate=12.0, priority=0.1)]
    ledger = gate(jobs, {'甲区': 5}, slots=3)  # 只给别的区提供回放样本
    ticket = ledger.tickets[0]
    assert ticket.zone_samples == 0 and not ticket.zone_sufficient
    assert ticket.verdict == REVIEW
    assert ticket.reason in {REASON_SPARSE_ZONE, REASON_ZONE_CONTROL}
    assert dict(ledger.zone_sample_counts).get('临时接管区', 0) == 0


def test_no_interval_ticket_held_not_released_when_slots_run_out():
    # 多张缺区间硬复核单 + 极少名额：拿不到名额的必须压后，不能直接放行。
    jobs = [make_job(f'M{i}', '甲区', estimate=10.0 + i, lower=None, upper=None, priority=0.3)
            for i in range(3)]
    assessments = tuple(make_assessment(job, lower=None, upper=None, uncertain=True) for job in jobs)
    replay = make_replay('甲区', 5)
    ledger = sign_release(jobs, assessments, replay, 1, TRIGGER, feature_stamp='fv-test')
    mapping = verdict_map(ledger)
    assert sum(1 for verdict, _ in mapping.values() if verdict == HOLD) == 2
    assert all(verdict != DIRECT for verdict, _ in mapping.values())
    for ticket in ledger.tickets:
        if ticket.verdict == HOLD:
            assert ticket.reason == REASON_SLOT_EXHAUSTED and not ticket.interval_ready
