"""Verify the candidate fields for each business term together in one Desktop read."""
import re
from .language import wording
from collections import defaultdict, deque
from dataclasses import dataclass, field as dataclass_field
from typing import Annotated

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from .analysis_budget import query_key
from .cancellation import check_cancelled
from .clarifications import ClarificationOption, ClarificationQuestion, scope_choice_text
from .database import now
from .engine.context.live_source import _LiveSession, find_adomd_dll, find_instances
from .engine.dax.artifact import _code_only
from .fields import CandidateField, field_ref
from .values import exact_values, lookup_fields


Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
MAX_COMPARISONS_PER_READ = 36
SCOPE_RECOMMENDATION_VERSION = 2


class ScopeCandidate(CandidateField):
    basis: str = Field(default='', max_length=400)


class ScopeCheck(BaseModel):
    model_config = ConfigDict(extra='forbid')
    term: Term
    # Accept earlier planner replies on input. Each member becomes its own check before reading.
    members: list[Term] = Field(default_factory=list, exclude=True)
    aliases: list[Term] = Field(default_factory=list, max_length=2)
    candidates: list[ScopeCandidate] = Field(min_length=1)


class ScopeResolution(BaseModel):
    model_config = ConfigDict(extra='forbid')
    field: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r'^F[1-9]\d*$')]
    value: str = Field(min_length=1, max_length=500)
    basis: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]


class VerifiedScopeQuestion(ClarificationQuestion):
    """Each selectable field comes from a backend read."""
    term: Term = Field(exclude=True)
    options: list[ClarificationOption] = Field(min_length=2)


@dataclass(frozen=True)
class Probe:
    term: str
    table: str
    column: str
    literals: tuple[str, ...]
    basis: str = dataclass_field(default='', compare=False)


def confirmed_filters(dictionary, term):
    """Only a single model-wide equality is interchangeable with a single lookup."""
    objects = {e['id']: (e['table'], e['name']) for e in dictionary.get('entries', []) if e['kind'] == 'column'}
    result = []
    for item in dictionary.get('business_dictionary', {}).get('items', []):
        if item['state'] != 'confirmed' or item['kind'] != 'term' or item['scope'] != 'model':
            continue
        if term.casefold() not in {s.casefold() for s in [item['title'], *item['aliases']]} or len(item['filters']) != 1:
            continue
        rule = item['filters'][0]
        target = objects.get(rule['object_id'])
        if target and len(rule['values']) == 1 and 0 < len(rule['values'][0]) <= 120:
            result.append((*target, rule['values'][0]))
    return result


def candidate_probes(scopes, ctx, bindings, hints, dictionary=None):
    """Prefer known leads. Add sibling levels only within an AI-selected hierarchy."""
    probes = []
    for scope in scopes:
        term = scope.term
        literals = [term]
        if not term.isdecimal():
            for alias in scope.aliases:
                if alias.casefold() not in {v.casefold() for v in literals}:
                    literals.append(alias)
        proposed = list(dict.fromkeys((c.table, c.column) for c in scope.candidates))
        reasons = {(c.table, c.column): c.basis for c in scope.candidates if c.basis}
        rules = confirmed_filters(dictionary or {}, term)
        known = [(b['table_name'], b['column_name']) for b in bindings if b['literal'].casefold() == term.casefold()]
        known.extend((table, column) for table, column, _ in rules)
        historical = sorted(hints.get(term.casefold(), ()), key=lambda pair: (pair not in proposed, pair))
        pairs = [p for p in known if ctx.has_column(*p)] + proposed[:1]
        pairs.extend(p for p in historical if ctx.has_column(*p))
        pairs.extend(proposed[1:])
        for table, name in proposed:
            level = re.fullmatch(r'(.+?)[\s_-]*([1-9]\d?)[a-zA-Z]?', name)
            if not level or level[1][-1].isdigit() or not ctx.has_column(table, name):
                continue
            siblings = re.compile(re.escape(level[1]) + r'[\s_-]*([1-9]\d?)([a-zA-Z]?)$', re.I)
            levels = [(int(m[1]), m[2], c.name) for c in ctx.tables[table] if (m := siblings.fullmatch(c.name))]
            number = int(level[2])
            levels.sort(key=lambda item: (item[0] >= number, abs(item[0] - number), bool(item[1])))
            pairs.extend((table, column) for _, _, column in levels)
        for table, column in dict.fromkeys(pairs):
            defined = [v for t, c, v in rules if (t, c) == (table, column) and not term.isdecimal()]
            spellings = tuple(dict.fromkeys([term, *defined, *literals]))[:3]
            pair = table, column
            if pair in known:
                basis = '会话或报表词典中已有确认的字段映射'
            elif pair in reasons:
                basis = '规划候选依据：' + reasons[pair]
            elif pair in historical:
                basis = '当前模型的历史查值记录含有该原词'
            elif pair not in proposed:
                basis = '该字段与规划候选属于同一组分类层级'
            else:
                basis = ''
            probes.append(Probe(term, table, column, spellings, basis))
    return list(dict.fromkeys(probes))


def next_scope_batch(probes, records):
    queues = defaultdict(deque)
    for p in probes:
        queues[p.term.casefold()].append(p)
    previous = defaultdict(list)
    rounds = defaultdict(set)
    for r in records:
        if r.get('scope_term'):
            topic = r['scope_term'].casefold()
            previous[topic, r['table'], r['column']].append(({v.casefold() for v in r['search_terms']}, r['ok']))
            rounds[topic].add(r['round'])
    selected, skipped = [], []
    # Interleave terms so a slow physical read does not monopolize the deadline.
    while any(queues.values()):
        for topic, queue in queues.items():
            while queue:
                p = queue.popleft()
                key = topic, p.table, p.column
                terms = {v.casefold() for v in p.literals}
                if any(terms == old or (ok and terms <= old) for old, ok in previous[key]):
                    continue
                if len(rounds[topic]) >= 2:
                    skipped.append((p, '该原词已完成两批定向核对'))
                    continue
                selected.append(p)
                previous[key].append((terms, False))
                break
    return selected, skipped


def scope_read_batches(probes):
    """Split long UNIONs locally without discarding candidates or asking the planner again."""
    batch = []
    comparisons = 0
    for p in probes:
        if comparisons + len(p.literals) > MAX_COMPARISONS_PER_READ:
            yield batch
            batch = []
            comparisons = 0
        batch.append(p)
        comparisons += len(p.literals)
    if batch:
        yield batch


def read_scope_batch(powerbi, model_id, probes):
    """Every requested comparison returns one indexed row, including exact misses."""
    results = [{'ok': False, 'profile': None, 'error': '候选字段不在当前模型中'} for _ in probes]
    with powerbi.lock:
        model, ctx = powerbi.require_live(model_id, unchanged=True)
        dtype = {(t, c.name): c.dtype for t, columns in ctx.tables.items() for c in columns}
        comparisons = {}
        for p in probes:
            if (p.table, p.column) in dtype:
                for literal in p.literals:
                    comparisons.setdefault((p.table, p.column, literal), len(comparisons))
        if not comparisons:
            return results, ''
        rows = []
        for (table, column, literal), index in comparisons.items():
            ref = field_ref(table, column)
            rows.append(f'VAR __pbiMatches = {exact_values(ref, literal)} RETURN '
                        f'ROW("__index", {index}, "__match", COALESCE(COUNTROWS(__pbiMatches), 0), '
                        f'"__value", MAXX(__pbiMatches, {ref} & ""))')
        query = 'EVALUATE ' + (rows[0] if len(rows) == 1 else 'UNION(\n' + ',\n'.join(rows) + '\n)')
        dll = find_adomd_dll(find_instances())
        if not dll:
            raise HTTPException(409, '未找到 Desktop 的 ADOMD 客户端')
        check_cancelled()
        with _LiveSession(model['port'], dll) as session:
            data = session.query(query, max_rows=len(rows) + 1, timeout_seconds=12)
    indexed = {}
    for row in data:
        row = {k.strip('[]'): v for k, v in row.items()}
        index = row.get('__index')
        if type(index) is not int or not 0 <= index < len(rows) or index in indexed:
            raise ValueError('精确查值返回的候选序号不完整或重复')
        indexed[index] = row
    checked_at = now()
    for i, p in enumerate(probes):
        if (p.table, p.column) not in dtype:
            continue
        values = []
        matched_terms = []
        for literal in p.literals:
            row = indexed.get(comparisons[p.table, p.column, literal], {})
            count, value = row.get('__match'), row.get('__value')
            if (type(count) is not int or count not in (0, 1) or '__value' not in row
                    or (count == 1 and (not isinstance(value, str) or not value or len(value) > 500))
                    or (count == 0 and value not in (None, ''))):
                results[i]['error'] = '精确查值返回不完整，仍需核实这个字段'
                break
            if count:
                matched_terms.append(literal)
                if value not in values:
                    values.append(value)
        else:
            results[i] = {'ok': True, 'error': '', 'profile': {
                'kind': 'exact', 'run_verified': True, 'dtype': dtype[p.table, p.column],
                'scope': '当前用户可读取的全模型范围，未应用报表页面筛选',
                'search_terms': list(p.literals), 'matched_terms': matched_terms, 'values': [{'value': v} for v in values],
                'truncated': False, 'checked_at': checked_at, 'dax_queries': []}}
    return results, query


def scope_evidence(records):
    groups = {}
    for r in records:
        if not r.get('scope_term'):
            continue
        term = r['scope_term']
        group = groups.setdefault(term.casefold(), {'term': term, 'matches': [], 'misses': [], 'incomplete': []})
        field = {'field': r['label'], 'table': r['table'], 'column': r['column']}
        if not r['ok']:
            group['incomplete'].append(field)
        elif r['profile']['values']:
            for entry in r['profile']['values']:
                group['matches'].append({**field, 'value': entry['value']})
        else:
            group['misses'].append(field)
    for r in records:
        group = groups.get(r.get('related_term', '').casefold())
        if not group:
            continue
        field = {'field': r['label'], 'table': r['table'], 'column': r['column']}
        if not r['ok']:
            group['incomplete'].append(field)
            continue
        profile = r['profile']
        if profile.get('truncated'):
            group['incomplete'].append({**field, 'reason': '取值清单已截断'})
        # Only actual matched values can be proposed. Unfiltered examples are not matches.
        if not profile.get('search_terms'):
            continue
        for entry in profile['values']:
            value = entry.get('value')
            if (isinstance(value, str) and value and len(value) <= 120 and not entry.get('value_truncated')
                    and (not group['term'].isdecimal() or value == group['term'])):
                match = {**field, 'value': value}
                if value.casefold() != group['term'].casefold():
                    match['match_kind'] = 'contains'
                group['matches'].append(match)
    return groups


def pending_scope_ids(groups, topic, records):
    pending = {key for key, group in groups.items()
               if key != topic and not group['incomplete'] and len(group['matches']) != 1}
    return [r['id'] for r in records if (r.get('scope_term') or r.get('related_term', '')).casefold() in pending]


def _match_option(term, match):
    ref = field_ref(match['table'], match['column'])
    decision = scope_choice_text(term, match['table'], match['column'], match['value'])
    return {'label': f"{match['column']} · {match['value']}"[:100], 'value': decision,
            'detail': f"{match['field']} · {ref}"[:240]}


def scope_question(group, reason):
    term = group['term']
    options = []
    seen = set()
    for m in group['matches']:
        option = _match_option(term, m)
        if len(option['value']) <= 1000 and option['value'] not in seen:
            options.append(option)
            seen.add(option['value'])
    if not options:
        options.append({'label': wording('指定字段和取值', 'Specify field and value'),
                        'value': wording(f'由我说明“{term}”在当前报表使用的字段和取值', f'I will specify the field and value for “{term}”')})
    if len(options) < 4:
        options.append({'label': wording('补充业务定义', 'Add a business definition'),
                        'value': wording(f'由我补充“{term}”的业务定义或适用范围', f'I will define the meaning or scope of “{term}”')})
    question = wording(f'本次分析中的“{term}”具体指哪个口径？', f'Which definition of “{term}” should this analysis use?')
    if '?' in term or '？' in term:
        question = wording('本次分析中的这个原词具体指哪个口径？', 'Which definition should this analysis use for the original term?')
        reason = wording(f'待确认原词为“{term}”。', f'Original term: “{term}”. ') + reason
    return VerifiedScopeQuestion(term=term, topic=wording('筛选口径', 'Filter scope'),
                                 question=question, context=reason[:400], options=options)


def offer_scope_expansion(card, group, ctx, entries=(), checked=()):
    if group['matches'] or not (group['misses'] or checked):
        return
    term = group['term']
    visited = {tuple(pair) for pair in checked}
    visited.update((item['table'], item['column']) for item in [*group['misses'], *group['incomplete']]
                   if 'field' in item)
    remaining = lookup_fields(ctx, term, entries, checked=visited)
    card['scope_expansion'] = None
    if remaining:
        count = min(len(remaining), MAX_COMPARISONS_PER_READ)
        option_id = chr(65 + len(card['options']))
        card['options'].append({
            'id': option_id, 'label': wording('继续扩大查询范围', 'Search more fields'),
            'value': wording(f'在另外 {count} 个字段中精确查找原值“{term}”',
                             f'Search {count} more {"field" if count == 1 else "fields"} for the exact value “{term}”'),
            'detail': '', 'recommendation': '',
        })
        card['scope_expansion'] = {'option_id': option_id, 'term': term, 'checked': sorted(visited)}


def question_scope(question, groups):
    text = question.casefold()
    for quoted in (True, False):
        found = []
        for group in groups.values():
            term = group['term'].casefold()
            pattern = '“' + re.escape(term) + '”' if quoted else _term_pattern(term)
            if re.search(pattern, text):
                found.append(group)
        if found:
            return found[0] if len(found) == 1 else None
    return None


def recommend_filter_option(card, term, matches, relationships, bindings=(), dictionary=None, *, user_text=''):
    """Attach advice to a verified option without selecting it or creating a binding."""
    options = {o['id']: o for o in card['options']}
    for option in options.values():
        option['recommendation'] = ''
    if len(matches) < 2:
        return
    literal = term.casefold()
    targets = {key: (m['table'], m['column'], m['value'].casefold()) for key, m in matches.items()}
    if user_text:
        named = []
        for key, match in matches.items():
            table, column = match['table'], match['column']
            names, _ = _column_sources(table, column, matches.values(), {})
            names.append(table + '[' + column.replace(']', ']]') + ']')
            if _named_by_user(user_text, term, names):
                named.append(key)
        if named:
            if len(named) == 1:
                options[named[0]]['recommendation'] = wording(
                    f'你在问题中为“{term}”写明了这个字段，选择它可按你给出的口径筛选。',
                    f'Your request names this field for “{term}”. Choose it to apply the filter you specified.')
            return
    prior = {(b['table_name'], b['column_name'], literal) for b in bindings if b['literal'].casefold() == literal}
    defined = {(t, c, v.casefold()) for t, c, v in confirmed_filters(dictionary or {}, term)}
    confirmed = prior | defined
    if confirmed:
        known = [key for key, target in targets.items() if target in confirmed]
        if len(confirmed) == len(known) == 1:
            options[known[0]]['recommendation'] = (
                wording(f'你在本次会话中已为“{term}”确认过这个字段，沿用它可保持统计口径一致。',
                        f'You previously chose this field for “{term}” in this chat. Using it keeps the figures consistent.')
                if prior else
                wording(f'业务词典已确认“{term}”使用这个字段和取值，选择它可沿用报表的统一口径。',
                        f'The business dictionary defines “{term}” with this field and value. Choose it to follow the report definition.'))
        return
    exact = [key for key, target in targets.items() if target[2] == literal]
    if len(exact) == 1:
        options[exact[0]]['recommendation'] = wording(
            f'这个选项完整匹配你输入的“{term}”，可以按该原值筛选。',
            f'This option matches the full value “{term}” you entered and can filter on that exact value.')
        return
    if not exact and len({target[2] for target in targets.values()}) != 1:
        return
    fields = {key: targets[key][:2] for key in (exact or targets)}
    one_side = _one_side_filter(fields, relationships)
    if one_side:
        key, reached = one_side
        value = matches[key]['value']
        examples = reached & {table for table, _ in fields.values()} or reached
        target = min(examples)
        if len(target) > 48:
            target = ''
        if len(reached) == 1:
            scope_zh = f'关联表（{target}）' if target else '关联的明细表'
            scope_en = target or 'the related detail table'
        else:
            scope_zh = (f'{target} 等 ' if target else '') + f'{len(reached)} 张关联表'
            scope_en = f'{len(reached)} related tables' + (f', including {target}' if target else '')
        options[key]['recommendation'] = wording(
            f'这个字段所在的表是一对多关系的“一”端。选中“{value}”后，{scope_zh}也会按这个值筛选。',
            f'Choosing “{value}” on the one side filters {scope_en}.')
        return
    recommended = _shared_filter(fields, relationships)
    if recommended:
        key, related_count = recommended
        value = matches[key]['value']
        tables = {table for other, (table, _) in fields.items() if other != key}
        target = next(iter(tables)) if len(tables) == 1 else ''
        if len(target) > 64:
            target = ''
        if related_count > 1:
            example_zh = f'{target} 等 ' if target else ''
            example_en = f', including {target}' if target else ''
            options[key]['recommendation'] = wording(
                f'在这里选择“{value}”，{example_zh}{related_count} 张关联表都会按这个值筛选，便于按同一口径汇总。',
                f'Choosing “{value}” filters {related_count} related tables together{example_en}.')
        else:
            target_zh = f'关联表 {target} ' if target else '关联表'
            target_en = target or 'the related table'
            options[key]['recommendation'] = wording(
                f'按这个字段筛选，{target_zh}也会只保留与“{value}”对应的记录。',
                f'Filtering here also limits {target_en} to records that match “{value}”.')


def _one_side_filter(fields, relationships):
    """A filter on any attribute of the one-side table propagates through its relationship key."""
    candidate_tables = {table for table, _ in fields.values()}
    if len(candidate_tables) < 2:
        return None
    details = defaultdict(set)
    for rel in relationships:
        if not rel.is_active or rel.from_table == rel.to_table:
            continue
        if rel.cardinality == 'many-to-one' and rel.cross_filter in ('single', 'both'):
            details[rel.to_table].add(rel.from_table)
        elif rel.cardinality == 'one-to-many' and rel.cross_filter == 'both':
            # A single-direction Tabular filter travels from To to From.
            details[rel.from_table].add(rel.to_table)

    ranked = []
    for table in candidate_tables:
        reached = {table}
        pending = [table]
        while pending:
            unseen = details[pending.pop()] - reached
            reached.update(unseen)
            pending.extend(unseen)
        reached.remove(table)
        if reached:
            # Prefer a lookup that actually filters the competing tables. Other outgoing
            # links explain the advice but do not break a tie between unrelated dimensions.
            coverage = len(candidate_tables & reached)
            ranked.extend((coverage, key, reached) for key, (owner, _) in fields.items() if owner == table)
    if not ranked:
        return None
    best = max(coverage for coverage, _, _ in ranked)
    winners = [(key, reached) for coverage, key, reached in ranked if coverage == best]
    return winners[0] if len(winners) == 1 else None


def _shared_filter(fields, relationships):
    """Older snapshots can establish direct filter flow even when they have no cardinality metadata."""
    candidates = set(fields.values())
    if len(candidates) != len(fields):
        return None
    # Tabular single-direction relationships propagate a filter from the To end to the From end.
    filters = defaultdict(set)
    for rel in relationships:
        lookup, detail = (rel.to_table, rel.to_column), (rel.from_table, rel.from_column)
        if rel.cardinality or not rel.is_active or rel.cross_filter not in ('single', 'both') or rel.to_table == rel.from_table:
            continue
        filters[lookup].add(detail)
        if rel.cross_filter == 'both':
            filters[detail].add(lookup)
    for key, field in fields.items():
        others = candidates - {field}
        if others <= filters[field] and all(field not in filters[other] for other in others):
            return key, len({table for table, _ in filters[field]})
    return None


def card_scope(card, groups):
    focused = question_scope(card['question'], groups)
    if not focused and card['context'].startswith(('待确认原词为“', 'Original term: “')):
        focused = question_scope(card['context'].split('”', 1)[0] + '”', groups)
    return focused


def annotate_card(card, groups, ctx, bindings=(), dictionary=None, *, user_text='', verified_term='', checked=()):
    """Only choices constructed from a verified match can become a conversation binding."""
    focused = groups.get(verified_term.casefold()) if verified_term else card_scope(card, groups)
    if not focused:
        return card
    if verified_term:
        offer_scope_expansion(card, focused, ctx, (dictionary or {}).get('entries', ()), checked)
    matches = {}
    shown = {o['value']: o['id'] for o in card['options']}
    for m in focused['matches']:
        option = _match_option(focused['term'], m)
        if option['value'] in shown:
            matches[shown[option['value']]] = m
    choices = {key: {k: m[k] for k in ('table', 'column', 'field', 'value')} for key, m in matches.items()
               if m['value'].casefold() == focused['term'].casefold()}
    if choices:
        card['scope_binding'] = {'literal': focused['term'], 'choices': choices}
    if matches:
        recommend_filter_option(card, focused['term'], {} if focused['incomplete'] else matches,
                                ctx.relationships, bindings, dictionary, user_text=user_text)
    return card


# Preserve source spelling, including leading zeros, when inventorying literal filters.
_CODE = r'(?<![A-Za-z0-9_.-])(?:[A-Za-z]+[0-9]+|[0-9]{3,})(?![A-Za-z0-9_.-])'
_CODE_LIST = re.compile(_CODE + r'(?:(?:[ \t、，,]+)' + _CODE + r')+')
_FILTER_LABEL = r'编号|编码|代码|成本中心|物料|订单|客户|供应商|筛选|包含|排除|包括|剔除'


def identifier_lists(question, *, filters_only=False):
    """Recognize literal ID enumerations without interpreting years or formatted amounts as IDs."""
    result = []
    for match in _CODE_LIST.finditer(question):
        if filters_only and not re.search('(?:' + _FILTER_LABEL + r')[为是：:\s]*$', question[:match.start()]):
            continue
        values = re.findall(_CODE, match[0])
        shapes = {re.sub(r'[0-9]', '#', value.upper()) for value in values}
        if len(shapes) != 1:
            continue
        if all(v.isdecimal() for v in values):
            if not all(len(v) >= 5 or (v.startswith('0') and len(v) >= 4) for v in values):
                continue
        result.append(list(dict.fromkeys(values)))
    if filters_only:
        listed = {v for values in result for v in values}
        for token in re.finditer(_CODE, question):
            value = token[0]
            if value in listed or (value.isdecimal() and not value.startswith('0')):
                continue
            before = re.search('(?:' + _FILTER_LABEL + r')[为是：:\s]*$', question[:token.start()])
            after = re.match(r'\s*(?:' + _FILTER_LABEL + ')', question[token.end():])
            if before or after:
                result.append([value])
                listed.add(value)
    return result


_MAPPING_VALUE = r'(?:"(?:[^"\n]|"")+"|[\w][\w.-]*)'
_MAPPING_ROW = re.compile(r'[ \t]*(?:[-*][ \t]+)?([\w][\w /&()-]*)[：:][ \t]*(' + _MAPPING_VALUE +
                          r'(?:[ \t]*[+、,，][ \t]*' + _MAPPING_VALUE + r')*)[ \t]*')
_REPORT_LABELS = {
    '时间范围', '分组', '分组维度', '维度', '指标', '度量', '单位', '指标与单位', '输出格式', '排序',
    'date range', 'time range', 'group by', 'grouping', 'dimension', 'metric', 'measure', 'unit', 'units',
    'format', 'sort',
}


def mapping_blocks(question):
    """Keep the original RHS literals of consecutive category: value declarations."""
    blocks, declared, block = [], [], []
    in_rules = False
    for line in question.splitlines():
        match = _MAPPING_ROW.fullmatch(line)
        if match and match[1].strip().casefold() not in _REPORT_LABELS:
            values = [v[1:-1].replace('""', '"') if v.startswith('"') else v
                      for v in re.findall(_MAPPING_VALUE, match[2])]
            block.extend(values)
            if in_rules:
                declared.extend(values)
        elif line.strip():
            if block:
                blocks.append(block)
            block = []
            in_rules = bool(re.search(r'(?:取数规则|类别映射|筛选原值|category mappings?|filter values?)'
                                      r'(?:如下)?[ \t：:]*$', line, re.I))
    return blocks + ([block] if block else []), declared


def requested_values(requested, mappings, known):
    values = dict.fromkeys(requested)
    for block in mappings:
        if any(v.casefold() in known for v in block):
            values.update(dict.fromkeys(block))
    return list(values)


def independent_scope_checks(checks, question, lists, *, requested=(), images=False):
    """Turn older member lists and enumerated IDs into individual candidate reads."""
    explicit = {s.term.casefold() for s in checks}
    extra = {}
    source = question.casefold()
    for check in checks:
        values = [v for v in check.members if images or re.search(_term_pattern(v), source)]
        for listed in lists:
            if any(v.casefold() == check.term.casefold() for v in listed):
                values.extend(listed)
        for value in values:
            key = value.casefold()
            if key in explicit:
                continue
            _, candidates = extra.setdefault(key, (value, {}))
            for c in check.candidates:
                candidates[c.table, c.column] = ScopeCandidate(table=c.table, column=c.column)
    originals = explicit | extra.keys() | {v.casefold() for v in requested}
    result = [s.model_copy(update={'members': [], 'aliases': [a for a in s.aliases if a.casefold() not in originals]})
              for s in checks]
    return result + [ScopeCheck(term=term, candidates=list(candidates.values())) for term, candidates in extra.values()]


def _field_pattern(table, column):
    quoted = field_ref(table, column)
    plain = table + '[' + column.replace(']', ']]') + ']'
    return '(?:' + re.escape(quoted.casefold()) + r'|(?<![\w\x27])' + re.escape(plain.casefold()) + ')'


def _filter_literals(code, table, column, *, keep_quotes=False, exclusions=False, variables=False, positive_only=False):
    """Read equality, IN and TREATAS filters, including literal tables bound by VAR."""
    ref = _field_pattern(table, column)
    atom = r'(?:"(?:[^"]|"")*"|-?\d+(?:\.\d+)?)'
    many = '(' + atom + '(?:,' + atom + ')*)'
    comparison = r'(?:={1,2}|<>)' if exclusions else r'={1,2}'
    visible = _code_only(code) if positive_only else ''
    negated = {m.end() for m in re.finditer(r'not\(*', visible)}

    def matches(pattern):
        return (m for m in re.finditer(pattern, code) if not positive_only or
                (visible[m.start()] != ' ' and m.start() not in negated))

    values = [m[1] for m in matches(ref + comparison + '(' + atom + r')(?=[),]|&&|\|\||$)')]
    lists = [m[1] for m in matches(r'treatas\(\{' + many + r'\},' + ref + r'\)')]
    lists.extend(m[1] for m in matches(ref + r'in\{' + many + r'\}'))
    if variables:
        for definition in matches(r'var([\w]+)=\{' + many + r'\}'):
            name, sequence = definition.groups()
            if any(matches(r'treatas\(' + re.escape(name) + ',' + ref + r'\)|' +
                           ref + 'in' + re.escape(name) + r'(?=[,)&|]|$)')):
                lists.append(sequence)
    for sequence in lists:
        values.extend(re.findall(atom, sequence))
    if keep_quotes:
        return set(values)
    return {_literal_value(v) for v in values}


def _literal_value(token):
    if token.startswith('"'):
        return token[1:-1].replace('""', '"')
    if token.isdecimal():
        return token.lstrip('0') or '0'
    return token


def filter_code(plan, ctx):
    code = '\n'.join(query_key(q.dax).casefold() for q in plan.queries)
    expressions = [query_key(m.expression).casefold() for m in ctx.measures if m.expression and
                   ('[' + m.name.replace(']', ']]') + ']').casefold() in code]
    return '\n'.join([code, *expressions])


def query_filters(code, ctx):
    """Only collect literals attached to an actual model column, including filters in measures."""
    filters = {}
    for table, columns in ctx.tables.items():
        for col in columns:
            name = '[' + col.name.replace(']', ']]') + ']'
            if name.casefold() not in code or not re.search(_field_pattern(table, col.name), code):
                continue
            literals = _filter_literals(code, table, col.name, exclusions=True, variables=True)
            if literals:
                filters[table, col.name] = literals
    return filters


def query_scope_checks(plan, ctx, question, records, requested):
    """A direct business plan must also verify the original literals it uses as filters."""
    checked = {(r['scope_term'].casefold(), r['table'], r['column'])
               for r in records if r.get('scope_term')}
    originals = {v.casefold(): v for v in requested}
    candidates = {}
    for (table, column), values in query_filters(filter_code(plan, ctx), ctx).items():
        for value in sorted(values):
            if not 0 < len(value) <= 120 or (value, table, column) in checked:
                continue
            term = originals.get(value)
            if term is None:
                match = re.search(_term_pattern(value), question, re.I)
                if not match:
                    continue
                term = match[0]
            candidates.setdefault(term, []).append(ScopeCandidate(table=table, column=column))
    return [ScopeCheck(term=term, candidates=fields) for term, fields in candidates.items()]


def missing_filter_values(records, plan, ctx, requested, dictionary=None, *, mappings=()):
    """Check each requested literal against its own field, including after a clarification."""
    if not requested and not mappings:
        return ''
    code = filter_code(plan, ctx)
    filters = query_filters(code, ctx)
    all_values = set().union(*filters.values())
    verified, selected = defaultdict(set), defaultdict(set)
    for r in records:
        if not r.get('scope_term') or not r['ok']:
            continue
        term, table, column = r['scope_term'].casefold(), r['table'], r['column']
        for item in r['profile']['values']:
            verified[term].add((table, column, item['value'].casefold()))
        chosen = r.get('confirmed_value') or r.get('adopted_value')
        if chosen is not None:
            selected[term].add((table, column, chosen.casefold()))
    missing = []
    # A matched RHS identifies a category mapping block. Other labelled prose (metrics,
    # grouping dimensions, output instructions) need not describe literal filters.
    for value in requested_values(requested, mappings, verified.keys() | all_values):
        key = value.casefold()
        choices = selected[key] or verified[key] or confirmed_filters(dictionary or {}, value)
        if choices:
            if any(v.casefold() in filters.get((t, c), ()) for t, c, v in choices):
                continue
        elif key in all_values:
            continue
        missing.append(value)
    if missing:
        return '请将下列原值分别用于各自核实的筛选字段：' + '、'.join(missing) + '。尚未核对的原值请逐项提交 scope_checks'
    return ''


def repeats_confirmed_choice(plan, choice, records):
    """A redundant citation may be dropped only when every query already applies the chosen filter."""
    if not choice or len(plan.scope_resolutions) != 1:
        return False
    decision = plan.scope_resolutions[0]
    value = choice['value'].casefold()
    if decision.field != choice['field'] or decision.value.casefold() != value:
        return False
    verified = {v['value'] for r in records
                if r.get('scope_term') and r['ok'] and (r['table'], r['column']) == (choice['table'], choice['column'])
                for v in r['profile']['values']}
    return applies_selected_values(plan.queries, choice['table'], choice['column'], [value], verified)


def applies_selected_values(queries, table, column, values, verified, *, exclusions=False):
    def quoted(items):
        return {'"' + v.casefold().replace('"', '""') + '"' for v in items}

    required = quoted(values)
    allowed = required | quoted(verified)
    for q in queries:
        applied = _filter_literals(query_key(q.dax).casefold(), table, column, keep_quotes=True,
                                   variables=True, exclusions=exclusions, positive_only=not exclusions)
        if not required <= applied <= allowed:
            return False
    return True


def filter_conflict(records, groups, plan):
    code = '\n'.join(query_key(q.dax).casefold() for q in plan.queries)
    for r in records:
        term = r.get('scope_term', '')
        if not r['ok'] or not term or not groups[term.casefold()]['matches']:
            continue
        values = _filter_literals(code, r['table'], r['column'], variables=True, exclusions=True)
        matched = {v.casefold() for v in r['profile']['matched_terms']}
        absent = {v.casefold() for v in r['search_terms']} - matched
        lost_zero = term.startswith('0') and term.isascii() and term.isdecimal() and str(int(term)) in values
        if values & absent or (lost_zero and term not in values):
            return term, f"{r['label']} 的真实查值与计划中 {field_ref(r['table'], r['column'])} 的筛选不一致，请核对“{term}”的字段和原始值。"
    return None


def _term_pattern(term):
    literal = re.escape(term.casefold())
    if term.isascii():
        return r'(?<![a-z0-9_])' + literal + r'(?![a-z0-9_])'
    return literal


def _named_by_user(user_text, term, names, quote=''):
    source = user_text.casefold()
    literal = _term_pattern(term)
    gap = r'[\s为是等于编号编码的:=：“”「」‘’"\'\-]{0,8}'
    for name in names:
        name = name.casefold()
        if not name or name == term.casefold():
            continue
        role = re.escape(name)
        if (re.search(role + gap + literal + '|' + literal + gap + role, source)
                or (quote and quote in source and name in quote and re.search(literal,quote))):
            return True
    return False


def _column_sources(table, column, matches, entry):
    names = [field_ref(table, column)]
    if not any(m['column'].casefold() == column.casefold() and m['table'] != table for m in matches):
        names.append(column)
        if entry.get('state') == 'confirmed':
            names.extend([entry.get('business_name', ''), *entry.get('aliases', [])])
    definitions = [entry.get('facts', {}).get('description', '')]
    if entry.get('state') == 'confirmed':
        definitions.append(entry.get('meaning', ''))
    return names, definitions


def immediate_scope_question(groups, ctx, user_messages, bindings, dictionary):
    """Offer an exact field collision immediately when no source can distinguish its hits."""
    entries = {(e['table'], e['name']): e for e in dictionary.get('entries', []) if e['kind'] == 'column'}
    for group in groups:
        term, matches = group['term'], group['matches']
        key = term.casefold()
        fields = {(m['table'], m['column']) for m in matches}
        if group['incomplete']:
            continue
        # Only ask about a term the user actually supplied. An attached image can
        # contain the field choice, which is available to the planner but not here.
        literal = re.compile(_term_pattern(term))
        turns = [m for m in user_messages if literal.search(m.content.casefold())]
        if not turns or any(m.images for m in turns) or user_messages[-1].images:
            continue
        if not matches and group['misses']:
            names = [m['column'] for m in group['misses']]
            if not (any(_named_by_user(m.content, term, names) for m in turns)
                    or any(m.name.casefold() == key for m in ctx.measures)):
                count = len(group['misses'])
                return scope_question(group, wording(f'已在 {count} 个候选字段核对原值“{term}”，均未命中。',
                                                     f'Checked {count} candidate {"field" if count == 1 else "fields"} '
                                                     f'without finding the exact value “{term}”.'))
        if len({(m['table'],m['column'],m['value']) for m in matches}) < 2:
            continue
        if any(m['value'].casefold() != key or m.get('match_kind') for m in matches):
            continue
        if any(b['literal'].casefold() == key for b in bindings):
            continue
        mappings = {(t, c, v.casefold()) for t, c, v in confirmed_filters(dictionary, term)}
        if len(mappings) == 1:
            continue
        # A measure can establish the field even when the question uses its business
        # name. Leave the choice and its validation to the planner if such a filter exists.
        dax_literal = key.replace('"', '""')
        expressions = '\n'.join(query_key(m.expression).casefold() for m in ctx.measures
                                if dax_literal in (m.expression or '').casefold())
        for table, column in fields | {(m['table'], m['column']) for m in group['misses']}:
            entry = entries.get((table, column), {})
            names, definitions = _column_sources(table, column, matches, entry)
            # Possible references merit review. Only select_scope can accept one.
            names.append(table + '[' + column.replace(']', ']]') + ']')
            if entry.get('state') == 'candidate':
                names.extend([entry.get('business_name', ''), *entry.get('aliases', [])])
            names = {n.casefold() for n in names if n and n.casefold() != key}
            if (any(n in m.content.casefold() for m in turns for n in names)
                    or any(text and literal.search(text.casefold()) for text in definitions)
                    or key in _filter_literals(expressions, table, column)):
                break
        else:
            return scope_question(group, wording('多个字段都含有这个原值。请选择本次用于筛选的字段。', 'Several fields contain this value. Which field should the filter use?'))
    return None


def select_scope(group, plan, ctx, user_text, bindings, dictionary):
    """Check a proposed interpretation against the actual hit and independent evidence."""
    term = group['term']
    matches = group['matches']
    choices = {(m['table'], m['column'], m['value']) for m in matches}
    declarations = [d for d in plan.scope_resolutions if any(d.field == m['field'] for m in matches)]
    dax = '\n'.join(query_key(q.dax) for q in plan.queries).casefold()
    measures = [m for m in ctx.measures if ('[' + m.name.replace(']', ']]') + ']').casefold() in dax]
    expressions = '\n'.join(query_key(m.expression).casefold() for m in measures)
    if not matches:
        used_measures = {(m.table,m.name) for m in measures}
        named = any(m.name.casefold() == term.casefold() for m in measures)
        reviewed = any(e['kind']=='measure' and (e['table'],e['name']) in used_measures and e['state']=='confirmed'
                       and term.casefold() in {s.casefold() for s in [e.get('business_name',''), *e.get('aliases',[])]}
                       for e in dictionary.get('entries',[]))
        if named or reviewed:
            return None, None
        for miss in group['misses']:
            table, column = miss['table'], miss['column']
            if (_named_by_user(user_text,term,[field_ref(table,column),column])
                    and term.casefold() in _filter_literals(dax,table,column)):
                # An explicitly requested field can legitimately give an empty business result.
                return None, None
        return None, scope_question(group, wording('已检查的候选字段尚无可用匹配，请补充这个原词的业务定义。', 'No candidate field matched. Please define the original term.'))
    if len(declarations) > 1:
        return None, scope_question(group, wording('同一原词有多种采用说明，需要确定本次使用的定义。', 'This term has several possible definitions. Choose one for this analysis.'))
    chosen = None
    if declarations:
        decision = declarations[0]
        chosen = next((m for m in matches if m['field'] == decision.field
                       and m['value'].casefold() == decision.value.casefold()), None)
        if not chosen:
            return None, scope_question(group, wording('规划使用的取值与实际读取的取值不一致。', 'The planned value differs from the observed field value.'))
    elif len(choices) == 1:
        chosen = matches[0]
    else:
        applied = [m for m in matches if m['value'].casefold() in _filter_literals(
            dax + '\n' + expressions, m['table'], m['column'])]
        if len({(m['table'],m['column'],m['value']) for m in applied}) == 1:
            chosen = applied[0]
    if chosen:
        table, column, value = chosen['table'], chosen['column'], chosen['value']
        used = value.casefold() in _filter_literals(dax+'\n'+expressions, table, column, variables=True, exclusions=True)
        if len(choices) == 1 and not group['incomplete'] and not chosen.get('match_kind'):
            return (chosen if used else None), None
        bound = value.casefold()==term.casefold() and any(b['literal'].casefold() == term.casefold()
            and (b['table_name'], b['column_name']) == (table, column) for b in bindings)
        entries = dictionary.get('entries', [])
        entry = next((e for e in entries if (e['kind'], e['table'], e['name']) == ('column', table, column)), {})
        names, definitions = _column_sources(table, column, matches, entry)
        basis = declarations[0].basis.casefold() if declarations else ''
        explicit = _named_by_user(user_text,term,names,basis)
        documented = any(text and basis and text.casefold() in basis and term.casefold() in text.casefold()
                         and value.casefold() in text.casefold() for text in definitions)
        mapped = {(t,c,v.casefold()) for t,c,v in confirmed_filters(dictionary,term)} == {(table,column,value.casefold())}
        defined = value.casefold() in _filter_literals(expressions, table, column)
        source_code=dax+'\n'+expressions
        declared_reference=bool(declarations and re.search(_field_pattern(table,column),source_code)
                                and ('"'+value.replace('"','""')+'"').casefold() in source_code)
        if (used or declared_reference) and (bound or explicit or mapped or defined or documented):
            return chosen, None
    return None, scope_question(group, wording('实际取值仍有多个可能的归属，或部分候选未能完成检查。请选择本次采用的范围。', 'Several fields may match, or some checks are incomplete. Choose the scope for this analysis.'))
