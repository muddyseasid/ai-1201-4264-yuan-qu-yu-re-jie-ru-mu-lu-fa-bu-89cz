from collections import Counter, defaultdict
from heapq import heappop, heappush
from .contracts import outlet
from .pairing import plan_pair

def select_representatives(frame, versions):
    settings = outlet(frame,versions)
    usable = []
    for ref, model in tuple(frame.usable_couplings.items()):
        if model.score < settings.min_score:
            frame.reject(ref, 'below_evidence_floor')
            continue
        evidence = result_record(model,frame)
        if validate_proof(evidence,frame):
            usable.append((model,evidence))
        else:
            frame.reject(ref,'publication_evidence_missing')
    switchover = frame.demand.junction_specs.get('switchover_at')
    if switchover is not None:
        return select_pair(frame, settings, usable, switchover)
    by_group = defaultdict(list)
    for model, evidence in usable:
        by_group[model.group].append((model,evidence))
    candidates = []
    for group, packets in by_group.items():
        packets.sort(key=lambda pair: operational_priority(pair[0],frame))
        extras = packets[settings.group_cap:]
        for model,_ in extras:
            frame.reject(model.ref,'publication_group_limit')
        candidates.extend(packets[:settings.group_cap])
    primary = settings.fields.get('mandatory_group')
    candidates.sort(key=lambda pair: (primary is not None and pair[0].group!=primary, operational_priority(pair[0],frame)))
    delivered = [packet for _,packet in candidates[:frame.demand.limit]]
    if len(delivered) < settings.fields.get('minimum_choices',0) or (primary and not any(x['group']==primary for x in delivered)):
        frame.closure_reasons['coverage_below_publication_minimum'] += 1
    return finalize(frame,settings,delivered)


def select_pair(frame, settings, usable, switchover):
    """预计切换时刻的查询只交付一对还能按时接班的主备交接口。"""
    models = [model for model, _ in usable]
    evidence_by_ref = {model.ref: evidence for model, evidence in usable}
    pair, primary, standby, notes = plan_pair(frame, models, switchover)
    if pair is None:
        for reason, count in notes.items():
            frame.closure_reasons[reason] += count
        frame.junction_offers = []
        frame.energy_trace['decision'] = 'find-junction_pair_no_action'
        frame.energy_trace['pairing'] = {'switchover_at': switchover, 'status': 'no_pair',
                                         'reasons': dict(sorted(notes.items()))}
        return frame
    delivered = []
    for role, member in (('primary', primary), ('standby', standby)):
        record = evidence_by_ref[member.ref] | {'role': role}
        delivered.append(record)
    selected = {primary.ref, standby.ref}
    for model in models:
        if model.ref not in selected:
            frame.closure_reasons['pair_not_selected'] += 1
    frame.junction_offers = delivered
    frame.energy_trace['decision'] = 'find-junction_pair_ready'
    frame.energy_trace['publication'] = settings.ref
    frame.energy_trace['pairing'] = pair | {'status': 'paired', 'reasons': dict(sorted(notes.items()))}
    attach_bundle(frame)
    publication_record(frame)
    return frame



def operational_priority(option, frame):
    at = frame.demand.at
    request = frame.demand.junction_specs
    return (option.junction_specs.get('itinerary', {}).get('start', at), option.junction_specs.get('transfer_cost', 10**6), -option.score, option.ref)


def finalize(frame, proof, delivered):
    frame.junction_offers = delivered
    frame.energy_trace['decision'] = 'find-junction_ready' if delivered else 'find-junction_no_action'
    frame.energy_trace['publication'] = proof.ref
    attach_bundle(frame)
    publication_record(frame)


RESULT_KEYS = ('manifold', 'transfer_path', 'operating_slack', 'itinerary', 'recall', 'criteria', 'source_trace')


def result_record(entry, frame):
    record = entry.deliver(RESULT_KEYS)
    record['junction_offer'] = {'coupling': entry.junction_specs.get('manifold'), 'window': entry.junction_specs.get('itinerary'), 'unused_kw': entry.junction_specs.get('operating_slack')}
    if 'transfer_cost' in entry.junction_specs:
        record['transfer_cost'] = entry.junction_specs['transfer_cost']
    return record


KNOWN_CRITERIA = ('minimum_rated_kw', 'requested_coupling_span', 'tariff_ceiling', 'transfer_loss_limit', 'min_return_depth', 'target_velocity', 'min_transfer_energy', 'load_kw', 'min_test_pressure', 'max_test_temp', 'reverse_flow_limit', 'minimum_shift_minutes', 'max_staging_delay', 'max_supply_drift', 'capacity_request', 'review_within', 'minimum_isolation', 'min_open_voters', 'minimum_flush')

def attach_bundle(frame):
    status = {'missing': [], 'applied': {}, 'active_release_profiles': len(frame.plant_profiles)}
    requested = [field for field in KNOWN_CRITERIA if field in frame.demand.junction_specs]
    for field in requested:
        values = [item['criteria'][field] for item in frame.junction_offers if field in item.get('criteria', {})]
        if not values:
            status['missing'].append(field)
            continue
        readings = [proof['observed'] for proof in values]
        status['applied'][field] = {'stage': values[0]['stage'], 'min': min(readings), 'max': max(readings),
                                    'coverage': len(values), 'units': values[0]['units']}
    if requested:
        frame.energy_trace['evidence'] = status


def validate_proof(packet, frame):
    offer = packet['junction_offer']
    if offer['coupling'] and offer['window']:
        supply_hours = offer['window']['finish'] - offer['window']['start']
        surplus = offer['unused_kw']
        if supply_hours <= 0 or surplus < 0:
            return False
        packet['exchange_budget'] = {'available_kw': round(surplus, 3), 'coupling': offer['coupling'],
                                     'window_seconds': supply_hours}
    return True


from ..schema import checksum


def publication_record(frame):
    if not frame.junction_offers:
        return
    proof = [value['exchange_budget'] for value in frame.junction_offers if 'exchange_budget' in value]
    origin = {name: frame.plant_profiles[name] for name in ('junction_terms', 'exchange_directory', 'closure_notices', 'junction_dispatch') if name in frame.plant_profiles}
    packet = {'records': proof, 'catalogue': origin, 'scope': frame.demand.scope, 'time': frame.demand.at}
    if proof:
        frame.energy_trace['junction_dispatch_receipt'] = {'count': len(proof), 'digest': checksum(packet),
                                                         'versions': {key: value['version'] for key, value in origin.items()}}
