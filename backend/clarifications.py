"""One business definition at a time, with explicit choices and a free-text alternative."""
import json
import re

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .database import encode, now
from .fields import field_ref
from .language import wording


class ClarificationOption(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    label: str = Field(min_length=1, max_length=100)
    value: str = Field(min_length=1, max_length=1000)
    detail: str = Field(default='', max_length=240)
    recommendation: str | None = Field(default=None, max_length=240)


class ClarificationQuestion(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    topic: str = Field(default_factory=lambda: wording('分析口径', 'Analysis scope'), min_length=1, max_length=40)
    question: str = Field(min_length=1, max_length=240)
    context: str = Field(default='', max_length=400)
    options: list[ClarificationOption] = Field(min_length=2, max_length=4)

    @field_validator('question')
    @classmethod
    def one_question(cls, value):
        if len(re.findall(r'[?？]', value)) > 1:
            raise ValueError('本轮只能确认一个问题')
        return value


QUESTION_RULES = '''口径讨论规则：每轮只确认一个最影响分析的问题，等待用户回答后再确认下一项。
不要在同一问题里同时追问费用分类、成本中心、年份和指标；不要把多个问题塞进 context 或选项。
提供 2～4 个围绕同一口径的可选项，用用户能读懂的标签说明差异。value 写完整含义，detail 可注明真实字段引用。
当一个选项最符合本次需求且有明确依据时，仅在该选项的 recommendation 写一句给业务用户的推荐理由，说明选择后会统计哪些数据或怎样符合用户要求。依据限于用户原话、已确认的业务定义或已核实的模型事实。依据不足、多个选项同样合理时省略 recommendation。推荐仍需用户确认。
筛选原值命中多个字段时，用户指定或已确认的口径优先。根据模型中已核实的基数和筛选方向，优先推荐有效一对多关系中能把筛选传到其他候选表的“一”端字段。该字段可以是表中的普通属性，筛选通过关联键传递。同在“一”端的多个字段仍需结合业务依据区分。
选项只是候选口径，不得将猜测的分类值说成模型实际存在的值；无法确认的值留给用户补充。
用户可选择一项并补充，也可完全自定义。后续只沿用用户实际确认的口径，不得把推荐当作选择，不得在等待确认时执行分析查询。
从历史中继承用户已明确和已确认的内容，不重复追问，不改动前面确认的条件；如果信息已足够，直接查询，不强行提问。
context 只简短说明用户已提供的信息；question 只问本轮这一项，不预告一连串后续问题。'''


def make_card(question, ctx):
    if not isinstance(question, ClarificationQuestion):
        # Older servers may still return prose containing several questions. Do not display it
        # as a multi-question form or manufacture business values from that prose.
        options = [ClarificationOption(label=f'[{m.name[:96]}'+('…]' if len(m.name)>96 else ']'),
                                       value=wording(f'使用模型已有度量值 [{m.name}]', f'Use the existing measure [{m.name}]')[:1000],
                                       detail=wording(f'来自 {m.table}', f'From {m.table}')[:240]) for m in ctx.measures[:4]]
        if len(options) < 2:
            options.append(ClarificationOption(label=wording('由我定义指标', 'Define a metric'),
                                               value=wording('使用用户补充的自定义指标口径', 'Use the custom metric I describe')))
        if len(options) < 2:
            options.insert(0, ClarificationOption(label=wording('先查看数据概览', 'Start with an overview'),
                value=wording('先按模型中可查询的指标做数据概览', 'Start with an overview of available measures')))
        question = ClarificationQuestion(topic=wording('分析指标', 'Metric'),
            question=wording('这次分析希望采用哪个指标口径？', 'Which metric should this analysis use?'), options=options)
    card = question.model_dump()
    conflicting_advice = sum(bool(o['recommendation']) for o in card['options']) > 1
    for index, option in enumerate(card['options']):
        option['id'] = chr(65 + index) if index < 26 else str(index + 1)
        option['recommendation'] = '' if conflicting_advice else option['recommendation'] or ''
    card['answered'] = False
    return card


def card_markdown(card):
    lines = [wording('### 确认', '### Confirm ') + card['topic'], '', card['question'], '']
    if card['context']:
        lines += [card['context'], '']
    for option in card['options']:
        line = f"- **{option['id']}. {option['label']}**" + wording('：', ': ') + option['value']
        if option['detail']:
            line += wording('（', ' (') + option['detail'] + wording('）', ')')
        if option.get('recommendation'):
            line += '\n  ' + wording('推荐此选项。', 'Recommended. ') + option['recommendation']
        lines.append(line)
    return '\n'.join(lines) + wording('\n\n可选择一项并补充说明，也可以直接填写自定义口径。',
                                     '\n\nChoose an option, add details or enter your own definition.')


def save_card(db, message_id, card):
    db.execute('INSERT INTO message_clarifications VALUES (?,?,?)', (message_id, encode(card), now()))


def scope_choice_text(term, table, column, value):
    ref, literal = field_ref(table, column), encode(value)
    return wording(f'本次将“{term}”按 {ref} 的实际取值 {literal} 筛选，保留已确定的其他口径',
                   f'Filter {ref} using the verified value {literal} for “{term}” and keep other confirmed conditions')


def single_value_card(card):
    """Present a pending legacy group choice with its current, single-value meaning."""
    binding = card.get('scope_binding', {})
    if binding.get('members'):
        term = binding['literal']
        card['context'] = wording(f'请选择“{term}”的筛选字段。其他原值会逐项核对。',
                                  f'Choose the filter field for “{term}”. Other values are checked individually.')
        for option in card['options']:
            choice = binding['choices'].get(option['id'])
            if choice:
                option['value'] = scope_choice_text(term, choice['table'], choice['column'], choice['value'])
        binding.pop('members')
    return card


def resolve_answer(db, conversation_id, reply):
    latest = db.one('SELECT id,role,status FROM messages WHERE conversation_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1',
                    (conversation_id,))
    if not latest or latest['id'] != reply.message_id or latest['role'] != 'assistant' or latest['status'] != 'complete':
        raise HTTPException(409, '这条口径问题已不是当前待确认项，请查看会话中的最新问题')
    row = db.one('SELECT payload FROM message_clarifications WHERE message_id=?', (reply.message_id,))
    if not row:
        raise HTTPException(422, '此回复没有待确认的口径问题')
    card = single_value_card(json.loads(row['payload']))
    option = next((o for o in card['options'] if o['id'] == reply.option_id), None)
    if reply.option_id and not option:
        raise HTTPException(422, '请选择当前问题提供的选项，或填写自定义口径')
    if not option and not reply.supplement:
        raise HTTPException(422, '请选择一个选项或补充你的口径')
    text = wording('口径确认 · ', 'Clarification · ') + f"{card['topic']}\n{card['question']}"
    if option:
        detail = option['detail']
        binding = card.get('scope_binding', {})
        choice = binding.get('choices', {}).get(option['id'])
        if choice:
            # The observation label belongs to the card's turn. Keep the field reference.
            detail = detail.removeprefix(choice['field'] + ' · ')
        expand = (card.get('scope_expansion') or {}).get('option_id') == option['id']
        meaning = wording('\n查询请求：', '\nSearch request: ') if expand else wording('\n采用口径：', '\nDefinition: ')
        text += wording('\n选择：', '\nSelection: ') + option['label'] + meaning + option['value']
        if detail:
            text += wording('\n选项说明：', '\nOption details: ') + detail
    if reply.supplement:
        text += wording('\n用户补充：', '\nAdditional details: ') + reply.supplement
    return text
