import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from heatjunction.desk import ExchangeDesk
from heatjunction.junction_dispatch import pairing


def listing(ref, manifold, **values):
    row = {'ref': ref, 'label': ref, 'group': 'g', 'field': '交接口 换热',
           'keywords': ['交接口'], 'starts': 0, 'ends': None, 'quality': 0.5,
           'manifold': manifold, 'available_kw': 100, 'available_from': 0,
           'available_to': 100000}
    row.update(values)
    return row


def edge(ref, origin, target, cost=1, cap=20):
    return {'ref': ref, 'starts': 0, 'origin': origin, 'target': target, 'cost': cost, 'cap': cap}


COMMON = {
    'commission_checks': [{'ref': 'p', 'starts': 0, 'low': 1, 'high': 1000, 'margin': 0.1}],
    'supply_window': [{'ref': 'w', 'starts': 0, 'start_field': 'available_from',
                       'end_field': 'available_to', 'span': 10, 'cutoff': 0}],
    'junction_dispatch': [{'ref': 'd', 'starts': 0, 'group_cap': 10, 'min_score': -100}],
}

QUERY = {'query': '交接口', 'at': 50000, 'scope': 'desk', 'limit': 10,
         'facts': {'heat_kw': 10, 'return_from': 'root', 'dispatch_at': 50000}}


def modules(*, listings, edges, **overrides):
    return COMMON | {'exchange_directory': list(listings), 'pipe_transfers': list(edges)} | overrides


def standard(*, standby=None, main=None, edges=None):
    listings = [listing('main', 'm-main', manifold_loss=1.0) if main is None else main,
                listing('backup', 'm-backup', manifold_loss=9.0) if standby is None else standby]
    edges = edges or [edge('a', 'root', 'm-main'), edge('b', 'root', 'm-backup', cost=2)]
    return modules(listings=listings, edges=edges)


class TestPrimaryStandbyPairing(TestCase):
    def setUp(self):
        self.root = TemporaryDirectory()
        self.addCleanup(self.root.cleanup)
        self.desk = ExchangeDesk(Path(self.root.name) / 'pairing.sqlite')

    def lookup(self, operations, **facts):
        self.desk.publish({'command': 'pair-seed', 'expected': 0, 'reason': 'pairing regression',
                           'operations': operations})
        query = QUERY | {'facts': QUERY['facts'] | facts}
        return self.desk.lookup(query)

    def pair_of(self, out):
        return {row['role']: row['ref'] for row in out['result'] if 'role' in row}

    def test_low_loss_primary_pairs_with_capacity_standby(self):
        out = self.lookup(standard(), switchover_at=50005)
        self.assertEqual(out['context']['decision'], 'find-junction_pair_ready')
        self.assertEqual(self.pair_of(out), {'primary': 'main', 'standby': 'backup'})
        self.assertEqual(len(out['result']), 2)
        pairing_view = out['context']['pairing']
        self.assertEqual(pairing_view['status'], 'paired')
        self.assertEqual(pairing_view['switchover_at'], 50005)
        self.assertEqual(pairing_view['supply_until'], 50010)
        self.assertGreater(pairing_view['standby_headroom_kw'], 0)

    def test_standby_only_enough_for_full_load_is_eliminated(self):
        # 只够满负荷的备站切换时负荷稍涨就断供：容量恰好等于热负荷也不行。
        # 用无投运余量的口径，让这站先通过投运容量核验，再由配对规则淘汰。
        operations = standard(standby=listing('backup', 'm-backup', manifold_loss=9.0,
                                               available_kw=10))
        operations['commission_checks'] = [{'ref': 'p', 'starts': 0, 'low': 1, 'high': 1000, 'margin': 0}]
        out = self.lookup(operations, switchover_at=50005)
        self.assertEqual(out['context']['decision'], 'find-junction_pair_no_action')
        self.assertEqual(out['result'], [])
        self.assertGreaterEqual(out['reasons'].get('standby_capacity_insufficient', 0), 1)

    def test_pair_on_same_return_pipe_is_refused(self):
        out = self.lookup(standard(
            standby=listing('backup', 'm-main', manifold_loss=9.0),
            edges=[edge('a', 'root', 'm-main')]), switchover_at=50005)
        self.assertEqual(out['context']['decision'], 'find-junction_pair_no_action')
        self.assertGreaterEqual(out['reasons'].get('shared_return_pipe', 0), 1)

    def test_pair_sharing_a_transfer_segment_is_refused(self):
        edges = [edge('trunk', 'root', 'mid'), edge('to-main', 'mid', 'm-main'),
                 edge('to-backup', 'mid', 'm-backup')]
        out = self.lookup(standard(edges=edges), switchover_at=50005)
        self.assertEqual(out['context']['decision'], 'find-junction_pair_no_action')
        self.assertGreaterEqual(out['reasons'].get('shared_return_pipe', 0), 1)

    def test_switching_time_must_fall_inside_primary_window(self):
        out = self.lookup(standard(), switchover_at=50020)
        self.assertEqual(out['context']['decision'], 'find-junction_pair_no_action')
        self.assertGreaterEqual(out['reasons'].get('switchover_outside_window', 0), 1)

    def test_standby_must_cover_original_completion(self):
        # 供热窗口改版后备站档期缩到切换时刻就截止，接不完剩余换热：该搭配失效。
        standby = listing('backup', 'm-backup', manifold_loss=9.0,
                          available_from=49990, available_to=50005)
        out = self.lookup(standard(standby=standby), switchover_at=50002)
        self.assertEqual(out['context']['decision'], 'find-junction_pair_no_action')

    def test_switchover_outside_primary_is_ignored_without_request_field(self):
        operations = modules(listings=[listing('main', 'm-main', manifold_loss=1.0),
                                       listing('backup', 'm-backup', manifold_loss=9.0)],
                             edges=[edge('a', 'root', 'm-main'), edge('b', 'root', 'm-backup', cost=2)],
                             supply_window=[{'ref': 'w', 'starts': 0, 'start_field': 'available_from',
                                             'end_field': 'available_to', 'span': 1000, 'cutoff': 0}])
        out = self.lookup(operations, switchover_at=70000)
        self.assertEqual(out['context']['decision'], 'find-junction_pair_no_action')

    def test_switchover_alias_is_normalised(self):
        self.desk.publish({'command': 'alias-seed', 'expected': 0, 'reason': 'alias',
                           'operations': standard()})
        query = QUERY | {'facts': QUERY['facts'] | {'changeover_at': 50005}}
        out = self.desk.lookup(query)
        self.assertEqual(out['context']['decision'], 'find-junction_pair_ready')
        self.assertEqual(self.pair_of(out), {'primary': 'main', 'standby': 'backup'})

    def test_withdrawn_standby_cannot_be_paired(self):
        operations = standard()
        self.desk.publish({'command': 'withdraw-seed', 'expected': 0, 'reason': 'withdraw',
                           'operations': operations, 'withdrawals': {'backup': True}})
        out = self.desk.lookup(QUERY | {'facts': QUERY['facts'] | {'switchover_at': 50005}})
        self.assertEqual(out['context']['decision'], 'find-junction_pair_no_action')

    def test_supply_window_revision_invalidates_pair_that_cannot_finish(self):
        # 供热窗口改版把任务拉长，备站档期再也接不完剩余换热：原搭配失效，目录空动作。
        foundation = standard(standby=listing('backup', 'm-backup', manifold_loss=9.0,
                                              available_to=50010))
        self.desk.publish({'command': 'window-seed', 'expected': 0, 'reason': 'window',
                           'operations': foundation})
        query = QUERY | {'facts': QUERY['facts'] | {'switchover_at': 50005}}
        before = self.desk.lookup(query)
        self.assertEqual(before['context']['decision'], 'find-junction_pair_ready')
        self.desk.publish({'command': 'window-rev', 'expected': 1, 'reason': 'window revision',
                           'operations': {'supply_window': [{'ref': 'w', 'starts': 0,
                                                              'start_field': 'available_from',
                                                              'end_field': 'available_to',
                                                              'span': 20, 'cutoff': 0}]}})
        after = self.desk.lookup(query)
        self.assertEqual(after['context']['decision'], 'find-junction_pair_no_action')
        self.assertEqual(after['result'], [])

    def test_no_pair_reports_explicit_empty_decision(self):
        out = self.lookup(modules(listings=[listing('main', 'm-main', manifold_loss=1.0)],
                                  edges=[edge('a', 'root', 'm-main')]), switchover_at=50005)
        self.assertEqual(out['result'], [])
        self.assertEqual(out['context']['decision'], 'find-junction_pair_no_action')


class TestPairingHelpers(TestCase):
    def test_capacity_requires_strict_headroom_over_load(self):
        from heatjunction.schema import HeatDispatch, JunctionReview
        frame = JunctionReview(HeatDispatch.parse(QUERY | {'facts': QUERY['facts'] | {'switchover_at': 50000}}))
        frame.internal['commission_envelope'] = {'low': 1, 'high': 1000, 'margin': 0.0,
                                                 'desired': 10.0, 'allowance': 10.0}
        exact, *_ = pairing.capacity_covers(frame, type('E', (), {'junction_specs': {'available_kw': 10}})())
        above, *_ = pairing.capacity_covers(frame, type('E', (), {'junction_specs': {'available_kw': 10.5}})())
        self.assertFalse(exact)
        self.assertTrue(above)

    def test_shared_segment_detection(self):
        class Entry:
            def __init__(self, ref, specs):
                self.ref = ref
                self.junction_specs = specs
        one = Entry('one', {'manifold': 'm1', 'transfer_path': ['e1', 'e2']})
        two = Entry('two', {'manifold': 'm2', 'transfer_path': ['e2', 'e3']})
        clean = Entry('three', {'manifold': 'm3', 'transfer_path': ['e9']})
        self.assertTrue(pairing.shares_return_pipe(one, two))
        self.assertFalse(pairing.shares_return_pipe(one, clean))
