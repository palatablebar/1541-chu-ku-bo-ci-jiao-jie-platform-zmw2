from collections import Counter, defaultdict
from hashlib import sha256
import json
from math import isfinite

from .contracts import (
    DIRECT,
    HOLD,
    MIN_ZONE_REPLAY_SAMPLES,
    REASON_HIGH_RISK,
    REASON_LOW_RISK,
    REASON_NO_INTERVAL,
    REASON_SLOT_EXHAUSTED,
    REASON_SPARSE_ZONE,
    REASON_ZONE_CONTROL,
    REASON_TEXT,
    RELEASE_POLICY_VERSION,
    REVIEW,
    ReleaseLedger,
    ReleaseReceipt,
    ReleaseTicket,
)


def validate_slots(slots):
    if type(slots) is not int or not 1 <= slots <= 60:
        raise ValueError('复核名额须是 1 到 60 的整数')
    return slots


def compact(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def mature_zone_samples(replay_vectors):
    """只统计回放窗口内已成熟（有实绩且非截尾）的本区样本。"""
    counts = Counter()
    for vector in replay_vectors:
        if vector.outcome is None or not vector.observed:
            continue
        counts[vector.cohort] += 1
    return counts


def has_credible_interval(assessment):
    return (assessment.lower is not None and assessment.upper is not None
            and isfinite(assessment.lower) and isfinite(assessment.upper))


def is_high_risk(job, trigger):
    """风险判定只认当班特征版本下冻结的估计与已命中的交接风险规则。

    合箱工位拥堵（MERGE_BOTTLENECK）属作业组织提示，不单独构成下巷高风险；
    大件互锁单在分派环节已暂停，不会进入放行名单。
    """
    handoff_hits = set(job.rule_hits) - {'MERGE_BOTTLENECK'}
    return job.estimate >= trigger or bool(handoff_hits)


def demand_reason(high_risk, interval_ready, zone_sufficient):
    # 缺可信区间与本区样本不足是硬复核条件，优先级高于一般高风险。
    if not interval_ready:
        return REASON_NO_INTERVAL
    if not zone_sufficient:
        return REASON_SPARSE_ZONE
    if high_risk:
        return REASON_HIGH_RISK
    return None


def build_tickets(jobs, assessments, replay_vectors, trigger):
    assessments_by_key = {item.raw.key: item for item in assessments}
    zone_samples = mature_zone_samples(replay_vectors)
    tickets = []
    for job in jobs:
        assessment = assessments_by_key.get(job.key)
        if assessment is None:
            raise ValueError('放行单缺少对应的校准评估')
        interval_ready = has_credible_interval(assessment)
        samples = zone_samples.get(job.cohort, 0)
        zone_sufficient = samples >= MIN_ZONE_REPLAY_SAMPLES
        high_risk = is_high_risk(job, trigger)
        reason = demand_reason(high_risk, interval_ready, zone_sufficient)
        tickets.append(ReleaseTicket(
            key=job.key,
            cohort=job.cohort,
            estimate=job.estimate,
            lower=assessment.lower,
            upper=assessment.upper,
            high_risk=high_risk,
            interval_ready=interval_ready,
            zone_samples=samples,
            zone_sufficient=zone_sufficient,
            needs_review=reason is not None,
            demand_reason=reason,
            verdict=DIRECT,  # 占位，由 sign_release 统一裁决
            reason=REASON_LOW_RISK,
            risk_rank=round(job.priority, 6),
        ))
    return tuple(tickets), tuple(sorted(zone_samples.items()))


def control_pick(tickets_by_zone):
    """每个作业区选一张对照复核单：只在区内存在需要复核的单时保留名额。

    优先高风险，其次风险权重最高；区内全部低风险可直接放行时不占用对照名额。
    """
    controls = {}
    for zone, members in tickets_by_zone.items():
        demand = [ticket for ticket in members if ticket.needs_review]
        if not demand:
            continue
        candidates = [ticket for ticket in demand if ticket.interval_ready]
        pool = candidates or demand
        controls[zone] = max(pool, key=lambda item: (item.high_risk, item.risk_rank, item.key))
    return controls


def sign_release(jobs, assessments, replay_vectors, slots, trigger, *, feature_stamp=''):
    """对已分派波次签发放行单。

    名额先按作业区轮转保留对照复核（每区至多一张），再按风险权重投给
    其余需要复核的单；名额用尽后仍需复核的单一律压后待核，绝不直接放行。
    """
    validate_slots(slots)
    tickets, zone_counts = build_tickets(jobs, assessments, replay_vectors, trigger)
    by_zone = defaultdict(list)
    for ticket in tickets:
        by_zone[ticket.cohort].append(ticket)
    controls = control_pick(by_zone)

    remaining = slots
    verdicts = {ticket.key: [ticket, None] for ticket in tickets}

    # 第一轮：作业区轮转，每区至多一张对照复核名额。
    zones = sorted(by_zone)
    for zone in zones:
        if remaining <= 0:
            break
        ticket = controls.get(zone)
        if ticket is None:
            continue
        verdicts[ticket.key][1] = (REVIEW, REASON_ZONE_CONTROL)
        remaining -= 1

    # 第二轮：其余需要复核的单按风险权重（高风险优先）竞争剩余名额。
    rest = [ticket for ticket in tickets
            if verdicts[ticket.key][1] is None and ticket.needs_review]
    rest.sort(key=lambda item: (not item.high_risk, -item.risk_rank, item.key))
    for ticket in rest:
        if remaining <= 0:
            verdicts[ticket.key][1] = (HOLD, REASON_SLOT_EXHAUSTED)
            continue
        verdicts[ticket.key][1] = (REVIEW, ticket.demand_reason)
        remaining -= 1

    signed = []
    for ticket in tickets:
        decision = verdicts[ticket.key][1]
        if decision is None:
            # 未占用名额、也无复核需求：区间完整且样本充足的低风险单。
            verdict, reason = DIRECT, REASON_LOW_RISK
        else:
            verdict, reason = decision
        signed.append(_replace(ticket, verdict, reason))

    used = slots - remaining
    held = sum(1 for ticket in signed if ticket.verdict == HOLD)
    ledger = ReleaseLedger(
        tickets=tuple(signed),
        slots=slots,
        used_slots=used,
        held=held,
        zone_sample_counts=zone_counts,
        feature_stamp=feature_stamp,
        policy_version=RELEASE_POLICY_VERSION,
    )
    return ledger


def _replace(ticket, verdict, reason):
    data = {field: getattr(ticket, field) for field in ticket.__dataclass_fields__}
    data['verdict'] = verdict
    data['reason'] = reason
    return ReleaseTicket(**data)


def release_fingerprint(ledger):
    # 决策按单号排序后入指纹，保证同批重跑、输入乱序时凭证一致。
    path = tuple(sorted((ticket.key, ticket.verdict, ticket.reason, ticket.estimate)
                        for ticket in ledger.tickets))
    trace = (('form', ledger.policy_version),
             ('slots', ledger.slots),
             ('x', ledger.feature_stamp),
             ('zones', ledger.zone_sample_counts),
             ('path', path))
    digest = sha256(compact(trace).encode('utf-8')).hexdigest()
    return ReleaseReceipt(
        stamp=digest[4:20],
        feature_stamp=ledger.feature_stamp,
        policy_version=ledger.policy_version,
        slots=ledger.slots,
        used_slots=ledger.used_slots,
        decisions=path,
    )


def release_evidence(ledger):
    counts = ledger.by_verdict()
    rows = [
        {'核对项': '放行单总数', '数量': len(ledger.tickets)},
        {'核对项': DIRECT, '数量': counts[DIRECT]},
        {'核对项': REVIEW, '数量': counts[REVIEW]},
        {'核对项': HOLD, '数量': counts[HOLD]},
        {'核对项': '复核名额', '数量': ledger.slots},
        {'核对项': '已用名额', '数量': ledger.used_slots},
        {'核对项': '名额结余', '数量': ledger.balance},
    ]
    rows.extend({'核对项': f'回放成熟样本·{zone}', '数量': samples}
                for zone, samples in ledger.zone_sample_counts)
    return rows


def release_rows(ledger):
    return [
        {
            '单号': ticket.key,
            '作业区': ticket.cohort,
            '估计': ticket.estimate,
            '可信区间': '–' if ticket.lower is None else f'{ticket.lower:.2f}–{ticket.upper:.2f}',
            '高风险': '是' if ticket.high_risk else '否',
            '本区回放样本': ticket.zone_samples,
            '放行结论': ticket.verdict,
            '原因码': ticket.reason,
            '依据': REASON_TEXT[ticket.reason],
        }
        for ticket in sorted(ledger.tickets, key=lambda item: (item.verdict, item.cohort, item.key))
    ]


def reconcile_release(ledger, dispatched_jobs):
    """逐单对账：放行账必须与已分派名单一一对应，结论和名额守恒。"""
    gate_keys = Counter(ticket.key for ticket in ledger.tickets)
    plan_keys = Counter(job.key for job in dispatched_jobs if job.state == '已分派')
    if gate_keys != plan_keys:
        raise ArithmeticError('放行单与已分派名单不能逐单对上')
    reviewed = sum(1 for ticket in ledger.tickets if ticket.verdict == REVIEW)
    if reviewed > ledger.slots or reviewed != ledger.used_slots:
        raise ArithmeticError('复核名额占用与放行账不平')
    for ticket in ledger.tickets:
        if ticket.verdict == DIRECT and (not ticket.interval_ready or ticket.needs_review):
            raise ArithmeticError(f'{ticket.key} 不满足直接放行条件')
    return True
