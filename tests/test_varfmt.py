import pytest

from c7n.exceptions import PolicyValidationError
from c7n.varfmt import VarFormat, invalid_inline_defaults
from c7n.utils import parse_date, format_string_values


def test_format_mixed():
    assert VarFormat().format("{x} abc {Y}", x=2, Y='a') == '2 abc a'


def test_format_pass_list():
    assert VarFormat().format("{x}", x=[1, 2, 3]) == [1, 2, 3]


def test_format_pass_int():
    assert VarFormat().format("{x}", x=2) == 2


def test_format_pass_empty():
    assert VarFormat().format("{x}", x=[]) == []
    assert VarFormat().format("{x}", x=None) is None
    assert VarFormat().format("{x}", x={}) == {}
    assert VarFormat().format("{x}", x=0) == 0


def test_format_string_values_empty():
    formatter = VarFormat().format
    assert format_string_values({'a': '{x}'}, x=None, formatter=formatter) == {
        'a': None
    }
    assert format_string_values({'a': '{x}'}, x={}, formatter=formatter) == {'a': {}}
    assert format_string_values({'a': '{x}'}, x=[], formatter=formatter) == {'a': []}
    assert format_string_values({'a': '{x}'}, x=0, formatter=formatter) == {'a': 0}


def test_format_manual_to_auto():
    # coverage check for stdlib impl behavior
    with pytest.raises(ValueError) as err:
        VarFormat().format("{0} {}", 1, 2)
    assert str(err.value) == (
        'cannot switch from manual field specification to automatic field numbering'
    )


def test_format_auto_to_manual():
    # coverage check for stdlib impl behavior
    with pytest.raises(ValueError) as err:
        VarFormat().format('{} {1}', 'a', 'b')
    assert str(err.value) == (
        'cannot switch from manual field specification to automatic field numbering'
    )


def test_format_date_fmt():
    d = parse_date("2018-02-02 12:00")
    assert VarFormat().format("{:%Y-%m-%d}", d, "2018-02-02")
    assert VarFormat().format("{}", d) == d


def test_load_policy_var_retain_type(test):
    p = test.load_policy(
        {
            'name': 'x',
            'resource': 'aws.sqs',
            'filters': [
                {'type': 'value', 'key': 'why', 'op': 'in', 'value': "{my_list}"},
                {'type': 'value', 'key': 'why_not', 'value': "{my_int}"},
                {'key': "{my_date:%Y-%m-%d}"},
            ],
        }
    )

    p.expand_variables(
        dict(my_list=[1, 2, 3], my_int=22, my_date=parse_date('2022-02-01 12:00'))
    )
    test.assertJmes('filters[0].value', p.data, [1, 2, 3])
    test.assertJmes('filters[1].value', p.data, 22)
    test.assertJmes('filters[2].key', p.data, "2022-02-01")


def test_format_inline_default_missing():
    assert VarFormat().format("{x|abc}") == 'abc'
    assert VarFormat().format("pre-{x|abc}-post") == 'pre-abc-post'
    assert VarFormat().format("{x|}") == ''


def test_format_inline_default_present():
    assert VarFormat().format("{x|abc}", x='real') == 'real'
    assert VarFormat().format("{x|abc}", x=[1, 2]) == [1, 2]
    assert VarFormat().format("{x|abc}", x=None) is None
    assert VarFormat().format("{x|abc}-{y}", x=3, y='z') == '3-z'


def test_format_inline_default_characters():
    # the default may hold dots, brackets and pipes
    assert VarFormat().format("{x|a.b[0]|c d}") == 'a.b[0]|c d'


def test_format_inline_default_lookups():
    env = {'REPO': 'c7n'}
    assert VarFormat().format("{env[REPO]|local}", env=env) == 'c7n'
    assert VarFormat().format("{env[MISSING]|local}", env=env) == 'local'
    assert VarFormat().format("{env[REPO]|local}") == 'local'
    assert VarFormat().format("{a[0]|x}-{a[5]|y}", a=['first']) == 'first-y'
    assert VarFormat().format("{p[meta][team]|none}", p={'meta': {}}) == 'none'
    assert VarFormat().format("{d.real|x}-{d.nope|y}", d=3) == '3-y'


def test_format_inline_default_lookup_keeps_type():
    assert VarFormat().format("{v[ids]|x}", v={'ids': [1, 2]}) == [1, 2]


def test_format_inline_default_escaped():
    assert VarFormat().format("{{x|abc}}") == '{x|abc}'


def test_format_pipe_without_identifier_unchanged():
    # A CloudWatch filter pattern is not a variable with a default.
    pattern = '{ ($.a = 1) || ($.b = 2) }'
    assert format_string_values(
        {'p': pattern}, formatter=VarFormat().format) == {'p': pattern}


def test_load_policy_inline_default(test):
    p = test.load_policy(
        {
            'name': 'x',
            'resource': 'aws.sqs',
            'filters': [
                {'tag:CostCenter': "{charge_code|unknown}"},
                {'tag:Owner': "{owner|nobody}"},
            ],
        }
    )
    p.expand_variables(p.get_variables({'owner': 'alice'}))
    test.assertJmes('filters[0]."tag:CostCenter"', p.data, 'unknown')
    test.assertJmes('filters[1]."tag:Owner"', p.data, 'alice')


def test_load_policy_var_defaults(test):
    p = test.load_policy(
        {
            'name': 'x',
            'resource': 'aws.sqs',
            'var-defaults': {
                'regions': ['us-east-1'],
                'max_age': 30,
                'charge_code': 'unknown',
                'empty': '',
                'role': 'arn:aws:iam::{account_id}:role/Default',
            },
            'filters': [
                {'type': 'value', 'key': 'a', 'op': 'in', 'value': '{regions}'},
                {'type': 'value', 'key': 'b', 'value': '{max_age}'},
                {'type': 'value', 'key': 'c', 'value': 'cc-{charge_code}'},
                {'type': 'value', 'key': 'd', 'value': '{empty}'},
                {'type': 'value', 'key': 'e', 'value': '{role}'},
                {'type': 'value', 'key': 'f', 'value': '{{charge_code}}'},
                {'type': 'value', 'key': 'g', 'value': '{account_id}-{missing}'},
            ],
        },
        config={'account_id': '123456789012'},
    )
    p.expand_variables(p.get_variables({'charge_code': 'oink'}))
    test.assertJmes('filters[0].value', p.data, ['us-east-1'])
    test.assertJmes('filters[1].value', p.data, 30)
    # a caller variable wins over the default
    test.assertJmes('filters[2].value', p.data, 'cc-oink')
    test.assertJmes('filters[3].value', p.data, '')
    test.assertJmes('filters[4].value', p.data, 'arn:aws:iam::123456789012:role/Default')
    test.assertJmes('filters[5].value', p.data, '{charge_code}')
    # no default, so the string is left as it was
    test.assertJmes('filters[6].value', p.data, '{account_id}-{missing}')
    # the defaults are expanded too
    test.assertJmes('"var-defaults".role', p.data, 'arn:aws:iam::123456789012:role/Default')


def test_load_policy_var_defaults_builtins_win(test):
    p = test.load_policy(
        {
            'name': 'x',
            'resource': 'aws.sqs',
            'var-defaults': {'account_id': 'nope', 'op': 'nope'},
            'filters': [{'type': 'value', 'key': 'a', 'value': '{account_id}'}],
            'actions': [{'type': 'mark-for-op', 'op': 'delete', 'days': 1,
                         'msg': 'x {op}@{action_date}'}],
        },
        config={'account_id': '123456789012'},
    )
    p.expand_variables(p.get_variables())
    test.assertJmes('filters[0].value', p.data, '123456789012')
    test.assertJmes('actions[0].msg', p.data, 'x {op}@{action_date}')


def test_load_policy_var_defaults_idempotent(test):
    p = test.load_policy(
        {
            'name': 'x',
            'resource': 'aws.sqs',
            'var-defaults': {'charge_code': 'unknown'},
            'filters': [{'type': 'value', 'key': 'a', 'value': '{charge_code}'}],
        }
    )
    p.expand_variables(p.get_variables())
    first = dict(p.data)
    p.expand_variables(p.get_variables())
    assert p.data == first


def test_var_defaults_schema_rejects_bad_name(test):
    from c7n.exceptions import PolicyValidationError
    with pytest.raises(PolicyValidationError):
        test.load_policy(
            {'name': 'x', 'resource': 'aws.sqs', 'var-defaults': {'a-b': 1}},
            validate=True)
    with pytest.raises(PolicyValidationError):
        test.load_policy(
            {'name': 'x', 'resource': 'aws.sqs', 'var-defaults': ['a']},
            validate=True)


@pytest.mark.parametrize('text', [
    '{x|abc}',
    '{x|}',
    'pre-{env[REPO]|local}-{y|a.b[0]|c d}',
    '{{x | escaped}}',
    '{{{x|y}}}',
    '{x|c d}',
    '{ ($.a = 1) || ($.b = 2) }',
    '{{ account | upper }}',
    '{name: Tags | [0]}',
    '{account_id}',
])
def test_valid_inline_defaults(text):
    assert invalid_inline_defaults(text) == []


@pytest.mark.parametrize('text, invalid', [
    ('{pattern|*{account_id}*}', '{pattern|*{account_id}'),
    ('{pattern|arn:aws:iam::*:role/*test*}', '{pattern|arn:aws:iam::*:role/*test*}'),
    ('{pattern|noway!}', '{pattern|noway!}'),
    ('{pattern | mydefault}', '{pattern | mydefault}'),
    ('{pattern |mydefault}', '{pattern |mydefault}'),
    ('{x|abc:>5}', '{x|abc:>5}'),
    ('{x|unclosed', '{x|unclosed'),
    ('{x|foo{{bar}}}', '{x|foo{{bar}'),
    ('{name| default}', '{name| default}'),
    ('{name|default }', '{name|default }'),
])
def test_invalid_inline_defaults(text, invalid):
    assert invalid_inline_defaults(text) == [invalid]


def test_policy_validate_rejects_invalid_inline_default(test):
    with pytest.raises(PolicyValidationError) as err:
        test.load_policy({
            'name': 'x',
            'resource': 'aws.sqs',
            'filters': [{'tag:Owner': '{owner | nobody}'}],
        })
    assert "'{owner | nobody}'" in str(err.value)
    assert 'var-defaults' in str(err.value)


def test_expand_variables_rejects_invalid_inline_default(test):
    p = test.load_policy({'name': 'x', 'resource': 'aws.sqs'})
    p.data['filters'] = [{'tag:Role': '{role|arn:aws:iam::*:role/x}'}]
    with pytest.raises(PolicyValidationError):
        p.expand_variables(p.get_variables())


def test_format_partial_preserves_escaped_and_other_fields():
    from c7n.utils import DeferredFormatString

    fmt = VarFormat()
    d = parse_date("2026-06-15 12:00:00")

    # Deploy pass with DeferredFormatString preserves distinction between {now} and {{now}}
    deferred = DeferredFormatString('now')
    assert fmt.format("{now:%Y-%m-%d}", now=deferred) == "{now:%Y-%m-%d}"
    assert fmt.format("{{now}}", now=deferred) == "{{now}}"
    assert fmt.format("{{now:-7d}}", now=deferred) == "{{now:-7d}}"
    assert fmt.format("{{{{now}}}}", now=deferred) == "{{{{now}}}}"
    assert fmt.format("{now:%Y-%m-%d} and {{now}}", now=deferred) == "{now:%Y-%m-%d} and {{now}}"
    assert fmt.format("{{other}}", now=deferred) == "{other}"

    # Runtime pass expands {now}, unescapes {{now}} -> {now}, and preserves unrelated syntax
    assert fmt.format_partial("{now}", now=d) is d
    assert fmt.format_partial("{now:%Y-%m-%d}", now=d) == "2026-06-15"
    assert fmt.format_partial("{{now}}", now=d) == "{now}"
    assert fmt.format_partial("{{now:%Y-%m-%d}}", now=d) == "{now:%Y-%m-%d}"
    assert fmt.format_partial("{{{{now}}}}", now=d) == "{{now}}"
    assert fmt.format_partial("{now:%Y-%m-%d} and {{now}}", now=d) == "2026-06-15 and {now}"
    assert fmt.format_partial("{op} on {now:%Y-%m-%d}", now=d) == "{op} on 2026-06-15"
    assert fmt.format_partial("{{ account }} - {{ region }}", now=d) == (
        "{{ account }} - {{ region }}"
    )
    assert fmt.format_partial("Alert {{ account }} - {{now}}", now=d) == (
        "Alert {{ account }} - {now}"
    )
    assert fmt.format_partial("{now_other}", now=d) == "{now_other}"

    # Inline defaults: {now} is always set, so its default is never used, and
    # defaults of other variables are left alone.
    assert fmt.format("{now|never}", now=deferred) == "{now}"
    assert fmt.format("{{now|never}}", now=deferred) == "{{now|never}}"
    assert fmt.format_partial("{now|never}", now=d) is d
    assert fmt.format_partial("{{now|never}}", now=d) == "{now|never}"
    assert fmt.format_partial("{op|none} {now:%Y}", now=d) == "{op|none} 2026"
