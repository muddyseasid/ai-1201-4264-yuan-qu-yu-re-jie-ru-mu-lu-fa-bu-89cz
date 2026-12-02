"""主备交接口配对（预计划切换时刻）。

调度在查询里给出 ``switchover_at``（预计切换时刻）时，目录不再逐站出单，而是
推荐**一对**主站/备站：

* 主站按平时的压损从低到高挑选（低压损的主站平时少耗电）；
* 备站在切换时刻接手，并且要一直供到主站原定完工 ``finish``；
* 备站必须能独自接下整单：可用容量覆盖带余量的整单，且不能只够满负荷——
  只够满负荷的备站在切换时负荷稍涨就会断供；
* 主站与备站不能走同一段回水管（同一接入点，或换热管线路径共用管段即视为同段）；
* 供热窗口改版后，若备站已经接不完剩余换热（剩余时长或档期截止不够），该搭配失效；
* 目录只交付还能按时接班的那一对；没有合格搭配时给出空动作与原因码。

主站按压损从低到高挑，备站在合格者里取余量最大的一站；主站压损须不高于备站，
否则低耗损站应当当主站、这一对角色该调换。
"""

from collections import Counter

from ..schema import number

# 低压损主站优先；缺少压损数据时排在最后。
NO_LOSS = float('inf')


def _specs(entry, name, default=None):
    return entry.junction_specs.get(name, default)


def _loss(entry):
    measured = _specs(entry, 'manifold_loss')
    return NO_LOSS if measured is None else float(measured)


def _cost(entry):
    measured = _specs(entry, 'transfer_cost')
    return NO_LOSS if measured is None else float(measured)


def _slack(entry):
    measured = _specs(entry, 'operating_slack')
    return float('-inf') if measured is None else float(measured)


def primary_order(entry):
    return (_loss(entry), _cost(entry), -entry.score, entry.ref)


def standby_order(entry):
    return (-_slack(entry), _loss(entry), _cost(entry), -entry.score, entry.ref)


def return_segments(entry):
    """返回该交接口走到的回水管身份：接入点，以及换热管线经过的每条管段。"""
    segments = set()
    manifold = _specs(entry, 'manifold')
    if manifold is not None:
        segments.add(('manifold', manifold))
    for edge in _specs(entry, 'transfer_path') or ():
        segments.add(('edge', edge))
    return segments


def shares_return_pipe(primary, standby):
    """主站与备站走同一段回水管时不能成对。"""
    return bool(return_segments(primary) & return_segments(standby))


def required_capacity(frame):
    """整单容量门槛：带投运余量的需求值；没有投运规则时退化为原始热负荷。"""
    envelope = frame.internal.get('commission_envelope') or {}
    if envelope:
        return envelope.get('allowance'), envelope.get('desired')
    desired = frame.demand.junction_specs.get('heat_kw')
    desired = number(desired, 'heat_kw', 0, 1_000_000) if desired is not None else 0.0
    return desired, desired


def capacity_covers(frame, standby):
    """备站能否独自接下整单并留有切换余量。

    返回 ``(ok, capacity, allowance, desired)``。只够满负荷（容量不超过热负荷）
    不算接得下——切换时负荷稍涨就会断供；有投运余量时还须覆盖带余量的整单。
    """
    ceiling = _specs(standby, 'available_kw')
    allowance, desired = required_capacity(frame)
    if ceiling is None:
        return False, None, allowance, desired
    ceiling = float(ceiling)
    # 严格大于门槛：恰好等于满负荷或恰好等于带余量门槛都不算留了切换余量。
    covers = ceiling > max(allowance, desired)
    return covers, ceiling, allowance, desired


def window_covers(frame, standby, switchover, finish):
    """备站能否在切换时刻接手并供到主站原定完工。

    接管的是剩余换热：备站档期必须覆盖 ``[switchover, finish]``——切换前已经
    开门，切换时刻还没到截止，并且原定完工仍未越过备站截止。供热窗口改版后若
    剩余换热接不完（完工晚于截止），这条搭配即失效。
    """
    contract = frame.internal.get('supply_contract')
    if not contract:
        return False
    opens = _specs(standby, contract['start_field'])
    stops = _specs(standby, contract['end_field'])
    if opens is None or stops is None:
        return False
    deadline = stops - contract['cutoff']
    return opens <= switchover < deadline and switchover < finish <= deadline


def evaluate_pair(frame, primary, standby, switchover, finish):
    """给一对主备做最终判定，附交接说明；不合格返回 ``(None, reason)``。"""
    if standby.ref == primary.ref:
        return None, 'same_junction'
    # 平时少耗电的低压损站应作为主站。若备站压损明确更低，这一对就该调换角色，
    # 不能把低耗损站降格当备站，否则平时会改用更高耗损的主站。缺压损数据时不比较。
    primary_loss, standby_loss = _loss(primary), _loss(standby)
    if standby_loss < primary_loss and primary_loss != NO_LOSS:
        return None, 'standby_should_be_primary'
    if shares_return_pipe(primary, standby):
        return None, 'shared_return_pipe'
    covers, capacity, allowance, desired = capacity_covers(frame, standby)
    if not covers:
        return None, 'standby_capacity_insufficient'
    if not window_covers(frame, standby, switchover, finish):
        return None, 'standby_can_not_finish'
    headroom = capacity - desired
    return {
        'primary': primary.ref,
        'standby': standby.ref,
        'switchover_at': switchover,
        'supply_until': finish,
        'standby_capacity_kw': round(capacity, 4),
        'standby_headroom_kw': round(headroom, 4),
        'allowance_kw': round(allowance, 4),
        'shared_return_pipe': False,
    }, None


def plan_pair(frame, candidates, switchover):
    """在所有可交付候选里挑出唯一一对主备。

    主站按压损从低到高尝试，每站配一个余量最大的合格备站；第一对成立即返回。
    返回 ``(pair, primary, standby, notes)``，没有合格搭配时前者为 ``None``。
    """
    notes = Counter()
    ordered = sorted(candidates, key=primary_order)
    for primary in ordered:
        itinerary = _specs(primary, 'itinerary') or {}
        start = itinerary.get('start')
        finish = itinerary.get('finish')
        if start is None or finish is None:
            notes['primary_missing_window'] += 1
            continue
        if not start < switchover < finish:
            notes['switchover_outside_window'] += 1
            continue
        for standby in sorted((entry for entry in candidates if entry.ref != primary.ref), key=standby_order):
            pair, reason = evaluate_pair(frame, primary, standby, switchover, finish)
            if pair is None:
                notes[reason] += 1
                continue
            return pair, primary, standby, notes
    return None, None, None, notes
