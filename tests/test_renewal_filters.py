"""续配检索的筛选隔离与截断池可达性回归。

对应需求：起送日/预算/账号类型/忌口等条件不得进入类目通道打分、
不得扰动未受限菜箱的类目分与融合排位；相同输入可复现；
组件避选与忌口各自独立生效、不漏滤；预算刷掉订阅箱后，
截断池内的单买备选仍然可达。
"""

import json

from harvestlane.model import Request
from harvestlane.renewal_recall.service import retrieve, retrieve_with_report
from tests.fixture import Base, DATA, QUERY

CONDITIONS = json.loads((DATA / 'operator_checks.json').read_text())


def box(key, title, *, group='weekly', price_cents=5000, subscription=True,
         tags=('周配鲜箱', '续配'), facets=None, ingredients=('carrot',),
         kinds=('base',), lanes=None):
    attributes = {
        'components': [{'kind': kind, 'quantity': 1, 'window': [0, 10**12]} for kind in kinds],
        'price_cents': price_cents,
        'delivery_route': 'south',
        'ingredients': list(ingredients),
    }
    if subscription:
        attributes['subscription_only'] = True
    if lanes is not None:
        attributes['lanes'] = list(lanes)
    return {
        'key': key,
        'revision': 1,
        'title': title,
        'body': title,
        'region': 'central',
        'group': group,
        'roles': [],
        'tags': list(tags),
        'facets': facets or {'route': 'board/near', 'class': '续配'},
        'starts': 0,
        'ends': 10**12,
        'attributes': attributes,
    }


def policy(*, term_cap=24, weights=None, floor=0.08):
    return {
        'aliases': {},
        'term_cap': term_cap,
        'selection': {'weights': weights or {'weekly': 3, 'monthly': 2, 'single': 1},
                      'max_per_group': 10, 'floor': floor, 'request_cap': 30},
        'guard': {'required_components': {'all': ['base']}, 'prohibited': []},
        'signal': {'baseline': 0.72, 'history': 1800, 'experiments': []},
        'operation': {'closed_days': [], 'max_wait': 14, 'deliveries': 2},
    }


class FilterCatalog(Base):
    def publish_catalog(self, records, rules=None):
        receipt = self.desk.catalog.promote(
            {'expected_epoch': 0, 'operator': 'filter-test',
             'records': records, 'policy': rules or policy()})
        self.assertEqual(len(receipt['rejected']), 0)
        self.snapshot = self.desk.catalog.read()
        return self.snapshot

    def request(self, facets, **overrides):
        raw = {'query': '周配鲜箱', 'at': 12000, 'limit': 10, 'facets': dict(facets)}
        raw.update(overrides)
        return Request.parse(raw)

    def scores(self, hits):
        return {hit.key: (hit.relevance, tuple((e.get('ranks') for e in hit.evidence)))
                for hit in hits}


class TestScoreIsolation(FilterCatalog):
    def test_planted_operator_conditions_do_not_move_recall(self):
        self.publish()  # 样本登记册
        view = self.desk.catalog.read()
        baseline = retrieve(view, Request.parse(QUERY))
        filtered = Request.parse({**QUERY, 'facets': {**QUERY['facets'], **CONDITIONS['accept']}})
        actual = retrieve(view, filtered)
        self.assertEqual([hit.key for hit in actual], [hit.key for hit in baseline])
        for left, right in zip(baseline, actual):
            self.assertEqual(left.relevance, right.relevance)
            self.assertEqual(left.evidence, right.evidence)

    def test_constraint_keys_never_enter_category_channel(self):
        records = [
            box(f'sub-{i:02d}', f'周配鲜箱订阅盒{i:02d}') for i in range(8)
        ] + [
            box('alt-a', '单买鲜箱备选甲', group='single', price_cents=1999,
                subscription=False, tags=('续配', '单次购买'), ingredients=('apple',)),
            box('alt-b', '单买鲜箱备选乙', group='single', price_cents=2499,
                subscription=False, tags=('续配', '单次购买'), ingredients=('pear',)),
        ]
        view = self.publish_catalog(records, policy(term_cap=3))
        clean = self.request({'class': '续配'})
        plain = retrieve(view, clean)

        # 四个条件同时携带、取值都不会排除任何菜箱；其中 account_type 的值
        # 即使与某些分面词同形，也只能作为约束，不得进入 facet 通道。
        guarded = self.request({
            'class': '续配',
            'delivery_from': '2026-12-01',
            'budget': '999999',
            'account_type': 'family',
            'avoid_tags': 'zzz-no-such-ingredient',
            'avoid': 'zzz-no-such-component',
        })
        guarded_hits, report = retrieve_with_report(view, guarded)
        self.assertTrue(report['constraints']['active'])
        self.assertEqual(report['denied'], {})
        self.assertEqual([hit.key for hit in guarded_hits], [hit.key for hit in plain])
        self.assertEqual(self.scores(guarded_hits), self.scores(plain))

        # 相同输入重复求值，结果逐字段一致（可复现）。
        again = retrieve(view, guarded)
        self.assertEqual([(h.key, h.relevance, h.evidence) for h in again],
                         [(h.key, h.relevance, h.evidence) for h in guarded_hits])

    def test_filter_value_matching_row_facet_does_not_boost_channel(self):
        # 约束键下的值若恰好等于某个行分面值，旧实现会把它计入 facet 投票；
        # 新实现按键隔离，类目佐证只来自非约束维度。
        records = [
            box('clean', '周配鲜箱干净盒', group='single', price_cents=1000,
                subscription=False, facets={'class': '续配', 'tier': 'family'}),
        ]
        view = self.publish_catalog(records)
        baseline = retrieve(view, self.request({'class': '续配'}))
        polluted = retrieve(view, self.request({'class': '续配', 'account_type': 'family'}))
        self.assertEqual([h.key for h in polluted], [h.key for h in baseline])
        self.assertEqual(polluted[0].relevance, baseline[0].relevance)


class TestIndependentExclusions(FilterCatalog):
    def setUp(self):
        super().setUp()
        self.records = [
            box('clean', '周配鲜箱干净盒', group='single', price_cents=1000,
                subscription=False, ingredients=('carrot',)),
            box('comp-bad', '周配鲜箱含豆腐盒', group='single', price_cents=1000,
                subscription=False, ingredients=('carrot',), kinds=('base', 'tofu')),
            box('ing-bad', '周配鲜箱含香菜盒', group='single', price_cents=1000,
                subscription=False, ingredients=('carrot', 'cilantro')),
            box('both-bad', '周配鲜箱双忌盒', group='single', price_cents=1000,
                subscription=False, ingredients=('cilantro',), kinds=('base', 'tofu')),
        ]
        self.view = self.publish_catalog(self.records)

    def test_component_avoidance_acts_alone(self):
        hits = retrieve(self.view, self.request({'class': '续配', 'avoid': 'tofu'}))
        self.assertEqual({h.key for h in hits}, {'clean', 'ing-bad'})

    def test_ingredient_avoidance_acts_alone(self):
        hits = retrieve(self.view, self.request({'class': '续配', 'avoid_tags': 'cilantro'}))
        self.assertEqual({h.key for h in hits}, {'clean', 'comp-bad'})

    def test_both_avoidances_together_leak_nothing(self):
        hits = retrieve(self.view, self.request(
            {'class': '续配', 'avoid': 'tofu', 'avoid_tags': 'cilantro'}))
        self.assertEqual({h.key for h in hits}, {'clean'})
        _, report = retrieve_with_report(self.view, self.request(
            {'class': '续配', 'avoid': 'tofu', 'avoid_tags': 'cilantro'}))
        self.assertEqual(report['denied'].get('REQUEST_EXCLUDES_COMPONENT'), 2)
        self.assertEqual(report['denied'].get('EXCLUDED_MENU'), 1)

    def test_ingredient_tags_accept_chinese_and_fullwidth_separators(self):
        hits = retrieve(self.view, self.request({'class': '续配', 'avoid_tags': '香菜,cilantro'}))
        self.assertEqual({h.key for h in hits}, {'clean', 'comp-bad'})

    def test_full_route_both_filters_leave_only_clean(self):
        decision = self.desk.find({
            'query': '周配鲜箱', 'at': 12000, 'limit': 10, 'request_id': 'avoid-both',
            'facets': {'class': '续配', 'avoid': 'tofu', 'avoid_tags': 'cilantro'},
        })
        self.assertEqual([item['key'] for item in decision['items']], ['clean'])
        # 组件避选在 M4 可见性阶段计数，忌口在召回约束层计数，均不丢失。
        self.assertEqual(decision['filtered'].get('REQUEST_EXCLUDES_COMPONENT'), 2)
        self.assertEqual(decision['filtered'].get('EXCLUDED_MENU'), 1)


class TestBudgetPoolReachability(FilterCatalog):
    def build_pool_catalog(self):
        records = [box(f'sub-{i:02d}', f'周配鲜箱订阅盒{i:02d}') for i in range(8)]
        records += [
            box('alt-a', '单买鲜箱备选甲', group='single', price_cents=1999,
                subscription=False, tags=('续配', '单次购买'), ingredients=('apple',)),
            box('alt-b', '单买鲜箱备选乙', group='single', price_cents=2499,
                subscription=False, tags=('续配', '单次购买'), ingredients=('pear',)),
        ]
        # term_cap=3 -> 截断池大小 9：8 个高分订阅箱 + 池内备选 alt-a；
        # alt-b 位于池外，用于界定“池内备选仍可达”的边界。
        return self.publish_catalog(records, policy(term_cap=3))

    def test_budget_knocks_subscriptions_but_pool_alternate_reaches(self):
        view = self.build_pool_catalog()
        baseline = retrieve(view, self.request({'class': '续配'}))
        baseline_map = {h.key: h.relevance for h in baseline}
        self.assertEqual([h.key for h in baseline],
                         [f'sub-{i:02d}' for i in range(8)] + ['alt-a'])

        budgeted = self.request({'class': '续配', 'budget': '3000'}, request_id='pool-budget')
        hits, report = retrieve_with_report(view, budgeted)
        self.assertEqual(report['truncation_pool'], 9)
        self.assertEqual(report['denied'], {f'MEMBER_BUDGET_LIMIT': 8})
        self.assertEqual([h.key for h in hits], ['alt-a'])
        # 池内备选的类目分未被预算过滤扰动。
        self.assertEqual(hits[0].relevance, baseline_map['alt-a'])

        decision = self.desk.find({
            'query': '周配鲜箱', 'at': 12000, 'limit': 10, 'request_id': 'pool-budget-e2e',
            'facets': {'class': '续配', 'budget': '3000'},
        })
        shown = [item['key'] for item in decision['items']]
        self.assertIn('alt-a', shown)
        self.assertFalse(any(key.startswith('sub-') for key in shown))
        self.assertEqual(decision['filtered'].get('MEMBER_BUDGET_LIMIT'), 8)

        # 相同请求经幂等键重试，返回完全相同的决定。
        replay = self.desk.find({
            'query': '周配鲜箱', 'at': 12000, 'limit': 10, 'request_id': 'pool-budget-e2e',
            'facets': {'class': '续配', 'budget': '3000'},
        })
        self.assertEqual(replay, decision)

    def test_top_level_filter_keys_are_normalized_into_facets(self):
        self.build_pool_catalog()
        decision = self.desk.find({
            'query': '周配鲜箱', 'at': 12000, 'limit': 10, 'request_id': 'top-level-budget',
            'facets': {'class': '续配'}, 'budget': 3000, 'account_type': 'family',
        })
        self.assertEqual([item['key'] for item in decision['items']], ['alt-a'])
        self.assertEqual(decision['filtered'].get('MEMBER_BUDGET_LIMIT'), 8)

    def test_account_type_single_blocks_subscription_boxes(self):
        view = self.build_pool_catalog()
        hits = retrieve(view, self.request({'class': '续配', 'account_type': 'single'}))
        # 8 个订阅箱全部带 subscription_only；池内 alt-a 为单买备选。
        self.assertEqual([h.key for h in hits], ['alt-a'])
