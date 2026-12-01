from dataclasses import dataclass, field
from hashlib import sha256
import json
import math
from typing import Mapping


class ContractError(ValueError):
    def __init__(self, label, issue=None):
        super().__init__(label if issue is None else f'{label}: {issue}')


class Conflict(ContractError):
    pass


class Missing(ContractError):
    pass


def encoded(value):
    wire = json.dumps(value,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(',',':'))
    return wire


def fingerprint(body):
    return sha256(bytes(encoded(body),'utf8')).hexdigest()


def mapping(value, label):
    if not isinstance(value,dict):
        raise ContractError(label,'OBJECT_REQUIRED')
    return value


def text(value, label, limit=256, *, blank=False):
    if not isinstance(value,str):
        raise ContractError(label,'TEXT_REQUIRED')
    if len(value)>limit or not (blank or value.strip()):
        raise ContractError(label,'TEXT_REQUIRED')
    return value.strip()


def identifier(value, label):
    clean = text(value,label,80)
    if clean != value or any(not (char.isalnum() or char in '._:-') for char in clean):
        raise ContractError(label,'INVALID_IDENTIFIER')
    return clean


def integer(value, label, minimum=0, maximum=(1<<53)-1):
    if type(value) is not int or value<minimum or maximum<value:
        raise ContractError(label,'INVALID_INTEGER')
    return value


def number(value, label, minimum=0, maximum=1):
    if isinstance(value,bool) or not isinstance(value,(int,float)):
        raise ContractError(label,'INVALID_NUMBER')
    if not minimum<=value<=maximum or not math.isfinite(value):
        raise ContractError(label,'INVALID_NUMBER')
    return float(value)


def sequence(value, label, maximum):
    if type(value) is list and len(value)<=maximum:
        return value
    raise ContractError(label,'INVALID_LIST')


def strings(value, label, size=30):
    if not isinstance(value,(list,tuple)) or len(value)>size:
        raise ContractError(label,'INVALID_LIST')
    options = []
    for entry in value:
        stripped = text(entry,label)
        if stripped not in options:
            options.append(stripped)
    return tuple(options)


class Read:
    def __init__(self, document, scope):
        self.document = mapping(document,scope)

    def field(self, label, default, cast, *args, **kwargs):
        return cast(self.document.get(label,default),label,*args,**kwargs)

    def restricted(self, name, default=None):
        return self.field(name,default,identifier)

    def attributes(self, label, limit):
        pairings = self.field(label,{},mapping)
        if len(pairings)>limit:
            raise ContractError(label,'TOO_MANY_KEYS')
        return pairings

    def facets(self, max_labels):
        return {identifier(key,'dimension'):text(value,'label') for key,value in self.attributes('facets',max_labels).items()}


#: 筛选条件键（含规范键与常见别名）-> 规范 facet 键。筛选条件是硬约束，
#: 不参与类目通道打分（见 renewal_recall.filters）。Request.parse 会把
#: 顶层的这些键归一进 ``facets``，与直接放在 facets 里的请求走同一条链路。
CONSTRAINT_FACET_ALIASES = {
    # 起送日 / 配送计划
    'delivery_from': 'delivery_from',
    'delivery_day': 'delivery_from',
    'delivery_date': 'delivery_from',
    'delivery_start': 'delivery_from',
    'start_day': 'delivery_from',
    'ship_day': 'delivery_from',
    'earliest_delivery': 'delivery_from',
    '起送日': 'delivery_from',
    # 预算（与 attributes.price_cents 同量纲）
    'budget': 'budget',
    'budget_cents': 'budget',
    'budget_max': 'budget',
    'budget_cap': 'budget',
    'budget_limit': 'budget',
    'max_price_cents': 'budget',
    'price_limit': 'budget',
    '预算': 'budget',
    # 账号类型
    'account_type': 'account_type',
    'account_kind': 'account_type',
    'member_type': 'account_type',
    'account': 'account_type',
    '账号类型': 'account_type',
    # 忌口食材
    'avoid_tags': 'avoid_tags',
    'avoid_ingredients': 'avoid_tags',
    'avoid_ingredient': 'avoid_tags',
    'ingredient_avoid': 'avoid_tags',
    'exclude_ingredients': 'avoid_tags',
    'forbidden_ingredients': 'avoid_tags',
    '忌口': 'avoid_tags',
    '忌口食材': 'avoid_tags',
    # 组件避选
    'avoid': 'avoid',
    'avoid_components': 'avoid',
    'avoid_parts': 'avoid',
    'excluded_components': 'avoid',
    'exclude_components': 'avoid',
    'component_avoid': 'avoid',
    '组件避选': 'avoid',
    # 组件类型标签（由 box_composition 按 kind_labels 裁决）
    'label': 'label',
}

#: 向后兼容的旧名称。
TOP_LEVEL_CONSTRAINT_FACETS = CONSTRAINT_FACET_ALIASES


def facet_filter_text(value):
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, (int, float)) and math.isfinite(value):
        return str(int(value)) if isinstance(value, float) and value.is_integer() else str(value)
    if isinstance(value, (list, tuple)):
        parts = [facet_filter_text(item) for item in value]
        return ','.join(part for part in parts if part)
    return ''


@dataclass(frozen=True)
class Request:
    query: str
    at: int
    region: str = 'central'
    actor: str = 'desk'
    roles: tuple = ()
    facets: Mapping = field(default_factory=dict)
    follow_up: str = ''
    limit: int = 5
    request_id: str = ''
    cursor: str = ''

    @classmethod
    def parse(cls, raw):
        body = Read(raw,'query payload')
        identity = body.restricted('request_id') if 'request_id' in body.document else ''
        facets = body.facets(16)
        for source, target in TOP_LEVEL_CONSTRAINT_FACETS.items():
            if source in body.document and target not in facets:
                rendered = facet_filter_text(body.document[source])
                if rendered:
                    facets[target] = text(rendered, source, 256)
        return cls(query=body.field('query','',text,512,blank=True),at=body.field('at',None,integer),
                   region=body.restricted('region','central'),actor=body.restricted('actor','desk'),
                   roles=body.field('roles',[],strings,16),facets=facets, request_id=identity,
                   limit=body.field('limit',5,integer,1,30),follow_up=body.field('follow_up','',text,256,blank=True),
                   cursor=body.field('cursor','',text,600,blank=True))


@dataclass(frozen=True)
class Candidate:
    key: str
    row: Mapping
    relevance: float
    evidence: tuple = ()
    signal: float = 1.0
    source: str = 'catalog'

    @property
    def score(self):
        return self.relevance*self.signal


def record(raw):
    scan = Read(raw,'catalog item')
    opens = scan.field('starts',0,integer)
    closing = scan.field('ends',(1<<53)-1,integer)
    if opens>=closing:
        raise ContractError('ends','EMPTY_WINDOW')
    details = scan.attributes('attributes',40)
    if len(encoded(details))>24000:
        raise ContractError('attributes','ATTRIBUTE_LIMIT')
    result = {'key':scan.restricted('key'),'revision':scan.field('revision',1,integer,1),
              'title':scan.field('title',None,text),'body':scan.field('body','',text,8000,blank=True),
              'group':scan.restricted('group','general'),'region':scan.restricted('region','central'),
              'roles':list(scan.field('roles',(),strings,24)),'tags':list(scan.field('tags',(),strings)),
              'facets':scan.facets(24),'attributes':details,'starts':opens,'ends':closing}
    return result
