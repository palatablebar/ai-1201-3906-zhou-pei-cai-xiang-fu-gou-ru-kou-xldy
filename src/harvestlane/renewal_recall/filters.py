"""续配检索的硬约束过滤层。

筛选条件（起送日、预算、账号类型、组件避选、忌口食材）只在多路融合排位
*之后* 作为独立阶段生效：

- 约束键不会进入 title/tag/facet 任一通道的查询项，因此不稀释类目分，
  也不会改变 RRF 融合名次；未受限菜箱的分数与排位与不带约束的请求完全一致。
- 过滤只按融合序剔除候选，不重排、不重算分数；排序键全部确定，
  相同输入必然得到相同结果。
- 组件避选（``avoid`` 中的配包件种类）与忌口食材（``avoid_tags`` 中的
  食材标签）是两条互相独立的谓词，分别判定、任一命中即剔除，
  不会因为另一条约束缺失而漏滤。
- 预算与账号类型是菜箱行属性上的硬约束；起送日涉及配送日历核算，
  仍由 ``delivery_schedule`` 在后续环节裁决，这里仅保证它不污染类目佐证。
"""

from collections import Counter
from dataclasses import dataclass, field
import re

from ..model import CONSTRAINT_FACET_ALIASES
from .contracts import normalized


#: 随请求携带、属于筛选约束而不是类目佐证的全部 facet 键（含别名）。
#: 打分时这些键的值不得进入 facet 通道的 declared 项。
CONSTRAINT_FACET_KEYS = frozenset(CONSTRAINT_FACET_ALIASES)

#: 规范约束键 -> 类别，便于回执与未来扩展。
CONSTRAINT_KIND = {
    'delivery_from': 'delivery',
    'budget': 'budget',
    'account_type': 'account',
    'avoid_tags': 'ingredients',
    'avoid': 'components',
    'label': 'component_label',
}

_SPLIT_RE = re.compile(r'[,，、;；\s]+')


def split_tags(value):
    """把逗号/顿号/空白分隔的标签串或列表规范化为去重集合。"""
    if value is None:
        return frozenset()
    if isinstance(value, (list, tuple, set, frozenset)):
        pieces = []
        for item in value:
            if isinstance(item, str):
                pieces.extend(_SPLIT_RE.split(item))
            elif isinstance(item, (int, float)) and not isinstance(item, bool):
                pieces.append(str(item))
    elif isinstance(value, str):
        pieces = _SPLIT_RE.split(value)
    elif isinstance(value, int) and not isinstance(value, bool):
        pieces = [str(value)]
    else:
        return frozenset()
    return frozenset(term for term in (normalized(piece) for piece in pieces) if term)


def parse_budget(value):
    """预算统一为 ``price_cents`` 同量纲的整数分；无法解析时视为无预算约束。

    与 ``delivery_schedule_rules.restrictions`` 的既有约定保持一致：
    纯十进制整数（含数字 JSON）即预算上限。
    """
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        if value != value or value in (float('inf'), float('-inf')) or value < 0:
            return None
        return int(value)
    text = str(value).strip()
    if not text:
        return None
    if re.fullmatch(r'\d+', text):
        return int(text)
    return None


@dataclass(frozen=True)
class Constraints:
    """一次续配检索附带的硬约束；空字段表示该维度不生效。"""

    account_type: str = ''
    budget_cents: int | None = None
    avoid_components: frozenset = field(default_factory=frozenset)
    avoid_ingredients: frozenset = field(default_factory=frozenset)
    delivery_from: str = ''

    @property
    def active(self):
        return bool(self.account_type or self.budget_cents is not None
                    or self.avoid_components or self.avoid_ingredients
                    or self.delivery_from)

    @classmethod
    def from_request(cls, request):
        facets = getattr(request, 'facets', None) or {}
        if not isinstance(facets, dict):
            facets = dict(facets)

        # 按规范键归集 facet 中的约束值；同一规范键只取第一个非空声明，
        # 显式规范键本身在别名表中，优先按插入顺序出现的声明。
        canonical = {}
        for key, value in facets.items():
            target = CONSTRAINT_FACET_ALIASES.get(key)
            if target is None or not isinstance(value, str):
                continue
            if value.strip() and target not in canonical:
                canonical[target] = value

        delivery = canonical.get('delivery_from')
        account = canonical.get('account_type')
        budget_raw = canonical.get('budget')
        component_raw = canonical.get('avoid')
        ingredient_raw = canonical.get('avoid_tags')

        # 允许调用方在 Request 上携带类型化字段（直接构造或未来的显式契约）。
        if not delivery:
            delivery = getattr(request, 'delivery_from', '') or ''
        if not account:
            account = getattr(request, 'account_type', '') or ''
        if budget_raw is None:
            typed_budget = getattr(request, 'budget_cents', None)
            if typed_budget is not None:
                budget_raw = typed_budget
        if not component_raw:
            component_raw = getattr(request, 'avoid_components', ())
        if not ingredient_raw:
            ingredient_raw = getattr(request, 'avoid_ingredients', ())

        return cls(
            account_type=normalized(account) if account else '',
            budget_cents=parse_budget(budget_raw),
            avoid_components=split_tags(component_raw),
            avoid_ingredients=split_tags(ingredient_raw),
            delivery_from=(delivery.strip() if isinstance(delivery, str) else str(delivery)),
        )

    def denial(self, row):
        """返回该菜箱命中的第一个拒绝码；全部通过返回 ``None``。"""
        attributes = row.get('attributes', {}) if isinstance(row, dict) else {}
        if not isinstance(attributes, dict):
            attributes = {}

        if self.avoid_components:
            kinds = set()
            for component in attributes.get('components', []) or []:
                if isinstance(component, dict):
                    kind = component.get('kind')
                    if isinstance(kind, str):
                        kinds.add(normalized(kind))
            if kinds & self.avoid_components:
                return 'REQUEST_EXCLUDES_COMPONENT'

        if self.avoid_ingredients:
            ingredients = set()
            for ingredient in attributes.get('ingredients', []) or []:
                if isinstance(ingredient, str):
                    ingredients.add(normalized(ingredient))
            if ingredients & self.avoid_ingredients:
                return 'EXCLUDED_MENU'

        if self.budget_cents is not None:
            price = attributes.get('price_cents')
            if isinstance(price, int) and not isinstance(price, bool) and price > self.budget_cents:
                return 'MEMBER_BUDGET_LIMIT'

        if self.account_type == 'single' and attributes.get('subscription_only') is True:
            return 'MEMBERSHIP_NEEDED'

        return None

    def describe(self):
        """用于检索回执的确定性摘要（不包含候选内容）。"""
        return {
            'active': self.active,
            'delivery_from': self.delivery_from or None,
            'account_type': self.account_type or None,
            'budget_cents': self.budget_cents,
            'avoid_components': sorted(self.avoid_components),
            'avoid_ingredients': sorted(self.avoid_ingredients),
        }


def scoring_facet_terms(request):
    """只保留类目佐证维度的 facet 值作为 facet 通道查询项。"""
    terms = set()
    facets = getattr(request, 'facets', None) or {}
    items = facets.items() if isinstance(facets, dict) else ()
    for key, value in items:
        if key in CONSTRAINT_FACET_KEYS or not isinstance(value, str):
            continue
        term = normalized(value)
        if term:
            terms.add(term)
    return terms


def apply_constraints(keys, rows, constraints):
    """按融合序遍历截断池，顺序无关地剔除受限菜箱。

    返回 ``(kept_keys, denied_counts, denial_by_key)``；
    ``kept_keys`` 保持输入的融合顺序，分数与名次由调用方原样复用。
    """
    denied = Counter()
    reasons = {}
    kept = []
    for key in keys:
        reason = constraints.denial(rows.get(key, {}))
        if reason is None:
            kept.append(key)
        else:
            denied[reason] += 1
            reasons[key] = reason
    return kept, dict(sorted(denied.items())), reasons
