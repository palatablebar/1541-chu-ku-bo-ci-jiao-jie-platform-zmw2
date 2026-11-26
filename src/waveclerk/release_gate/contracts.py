from dataclasses import dataclass

RELEASE_POLICY_VERSION = 'waveclerk.release.20261126.v1'

# 当班默认复核名额（可由入口在 1–60 之间覆盖）
DEFAULT_REVIEW_SLOTS = 6

# 每个有当班单的作业区，至少要在回放窗口积累多少条成熟实绩，
# 低于该数即判定本区样本不足，区内单一律需要复核。
MIN_ZONE_REPLAY_SAMPLES = 3

# 放行单三种结论
DIRECT = '直接放行'
REVIEW = '先复核'
HOLD = '压后待核'

# 需要复核的原因码
REASON_HIGH_RISK = 'HIGH_RISK_RELEASE'
REASON_NO_INTERVAL = 'NO_CREDIBLE_INTERVAL'
REASON_SPARSE_ZONE = 'ZONE_SAMPLE_INSUFFICIENT'
# 各区对照复核（防止抄表错误整批漏过去）
REASON_ZONE_CONTROL = 'ZONE_CONTROL_REVIEW'
REASON_LOW_RISK = 'LOW_RISK_RELEASE'
REASON_SLOT_EXHAUSTED = 'REVIEW_SLOT_EXHAUSTED'

REASON_TEXT = {
    REASON_HIGH_RISK: '高风险单，先复核再下巷',
    REASON_NO_INTERVAL: '缺可信区间，禁止直接放行',
    REASON_SPARSE_ZONE: '本区回放成熟样本不足，需对照复核',
    REASON_ZONE_CONTROL: '本区对照复核名额',
    REASON_LOW_RISK: '风险可控且区间完整，直接放行',
    REASON_SLOT_EXHAUSTED: '复核名额已用完，压后待核',
}


@dataclass(frozen=True, slots=True)
class ReleaseTicket:
    key: str
    cohort: str
    estimate: float
    lower: float | None
    upper: float | None
    high_risk: bool
    interval_ready: bool
    zone_samples: int
    zone_sufficient: bool
    needs_review: bool
    demand_reason: str | None
    verdict: str
    reason: str
    risk_rank: float

    def __post_init__(self):
        if self.verdict not in (DIRECT, REVIEW, HOLD):
            raise ValueError('放行结论必须是直接放行、先复核或压后待核')
        if self.verdict == REVIEW and not self.reason:
            raise ValueError('先复核的单据必须登记复核原因')
        if not isinstance(self.zone_samples, int) or self.zone_samples < 0:
            raise ValueError('本区回放样本数必须是非负整数')
        if self.zone_sufficient and self.zone_samples < MIN_ZONE_REPLAY_SAMPLES:
            raise ValueError('样本充足标记与样本数不一致')


@dataclass(frozen=True, slots=True)
class ReleaseLedger:
    tickets: tuple[ReleaseTicket, ...]
    slots: int
    used_slots: int
    held: int
    zone_sample_counts: tuple[tuple[str, int], ...]
    feature_stamp: str
    policy_version: str

    def __post_init__(self):
        if self.used_slots > self.slots:
            raise ArithmeticError('复核名额不能超发')
        reviewed = sum(1 for ticket in self.tickets if ticket.verdict == REVIEW)
        if reviewed != self.used_slots:
            raise ArithmeticError('放行账与复核名额占用不一致')
        if self.held != sum(1 for ticket in self.tickets if ticket.verdict == HOLD):
            raise ArithmeticError('压后待核数量与放行账不符')
        keys = [ticket.key for ticket in self.tickets]
        if len(keys) != len(set(keys)):
            raise ArithmeticError('放行单不得重复登记同一单号')
        for ticket in self.tickets:
            if ticket.verdict == DIRECT and (ticket.needs_review or not ticket.interval_ready):
                raise ArithmeticError(f'{ticket.key} 不满足直接放行条件')
            if ticket.verdict in (REVIEW, HOLD) and not ticket.reason:
                raise ArithmeticError(f'{ticket.key} 缺少复核或压后原因')

    @property
    def balance(self):
        return self.slots - self.used_slots

    def by_verdict(self):
        counts = {DIRECT: 0, REVIEW: 0, HOLD: 0}
        for ticket in self.tickets:
            counts[ticket.verdict] += 1
        return counts


@dataclass(frozen=True, slots=True)
class ReleaseReceipt:
    stamp: str
    feature_stamp: str
    policy_version: str
    slots: int
    used_slots: int
    decisions: tuple[tuple[str, str, str, str], ...]
