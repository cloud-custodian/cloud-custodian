import re
from string import Formatter
from c7n.utils import DeferredFormatString


# An inline default, as in {name|default}. The name is an identifier with
# optional .attr or [key] lookups, as in {env[REPO]|local}. Other text
# with a pipe in braces, such as a CloudWatch filter pattern, does not match
# and keeps its current handling.
NAME = r'[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*|\[[^\]{}]*\])*'
INLINE_DEFAULT = re.compile(r'^(%s)\|(.*)$' % NAME, re.DOTALL)

# Text that looks like an inline default, spaces allowed, and the form that
# is valid. The default text holds no braces, so it cannot nest a variable. It
# holds no ':' or '!', which would start a format spec or conversion. It does
# not start or end with a space.
INLINE_DEFAULT_START = re.compile(r'\{\s*%s\s*\|' % NAME)
INLINE_DEFAULT_FIELD = re.compile(
    r'\{%s\|(?:[^{}:!\s](?:[^{}:!]*[^{}:!\s])?)?\}' % NAME)


def _deferred_pattern(names):
    alts = '|'.join(re.escape(n) for n in sorted(names))
    return re.compile(rf'(\{{+)((?:{alts})(?:[.\[!:|][^}}]*)?)(\}}+)')


def invalid_inline_defaults(text):
    """Return the inline defaults in text that are not valid.

    A valid inline default is {name|text}, with no spaces around the '|',
    and no '{', '}', ':' or '!' in the text.
    """
    invalid = []
    for start in INLINE_DEFAULT_START.finditer(text):
        # Outside a field, '{{' is an escaped brace. In a run of '{', an odd
        # count means the last one opens a field.
        pos = start.start()
        run = pos + 1 - len(text[:pos + 1].rstrip('{'))
        if run % 2 == 0:
            continue
        if INLINE_DEFAULT_FIELD.match(text, pos):
            continue
        end = text.find('}', start.end())
        invalid.append(text[start.start():end + 1 if end != -1 else len(text)])
    return invalid


class VarFormat(Formatter):
    """Behaves like the stdlib formatter, with two additional behaviors.

    When a string has no format_spec and only contains a single expression,
    retain the type of the source object.

    A field can give a default for a missing variable as ``{name|default}``.
    The name can use lookups, as in ``{env[REPO]|local}``. The default applies
    when the variable, key, index or attribute is missing. The default is a
    string. Use invalid_inline_defaults to check the form before formatting.

    inspired by https://pypyr.io/docs/substitutions/format-string/
    """

    def get_field(self, field_name, args, kwargs):
        match = INLINE_DEFAULT.match(field_name)
        if not match:
            return super().get_field(field_name, args, kwargs)
        name, default = match.groups()
        try:
            return super().get_field(name, args, kwargs)
        except (KeyError, IndexError, AttributeError):
            return default, name

    def _vformat(
        self, format_string, args, kwargs, used_args, recursion_depth, auto_arg_index=0
    ):
        # This is mostly verbatim from stdlib format.Formatter._vformat
        # https://github.com/python/cpython/blob/main/Lib/string.py
        #
        # we have to copy alot of std logic to override the str cast

        if recursion_depth < 0:
            raise ValueError('Max string recursion exceeded')
        result = []
        for literal_text, field_name, format_spec, conversion in self.parse(
            format_string
        ):

            # output the literal text
            if literal_text:
                result.append((literal_text, True, None))

            # if there's a field, output it
            if field_name is not None:
                # this is some markup, find the object and do
                #  the formatting

                # handle arg indexing when empty field_names are given.
                if field_name == '':
                    if auto_arg_index is False:
                        raise ValueError(
                            'cannot switch from manual field '
                            'specification to automatic field '
                            'numbering'
                        )
                    field_name = str(auto_arg_index)
                    auto_arg_index += 1
                elif field_name.isdigit():
                    if auto_arg_index:
                        raise ValueError(
                            'cannot switch from manual field '
                            'specification to automatic field '
                            'numbering'
                        )
                    # disable auto arg incrementing, if it gets
                    # used later on, then an exception will be raised
                    auto_arg_index = False

                # given the field_name, find the object it references
                #  and the argument it came from
                obj, arg_used = self.get_field(field_name, args, kwargs)
                used_args.add(arg_used)

                # do any conversion on the resulting object
                obj = self.convert_field(obj, conversion)

                # expand the format spec, if needed
                format_spec, auto_arg_index = self._vformat(
                    format_spec,
                    args,
                    kwargs,
                    used_args,
                    recursion_depth - 1,
                    auto_arg_index=auto_arg_index,
                )

                # defer format
                result.append((obj, False, format_spec))

        deferred = {
            k for k, v in kwargs.items() if isinstance(v, DeferredFormatString)
        }
        if deferred:
            # Coalesce adjacent literal chunks (Formatter.parse splits {{ / }}
            # across chunks) and re-escape any literal {deferred...} so a later
            # runtime pass can distinguish escaped {{now}} from live {now}.
            pat = _deferred_pattern(deferred)
            merged = []
            for item in result:
                if item[1] and merged and merged[-1][1]:
                    merged[-1] = (merged[-1][0] + item[0], True, None)
                else:
                    merged.append(item)
            result = [
                (
                    pat.sub(
                        lambda m: m.group(1) * 2 + m.group(2) + m.group(3) * 2,
                        obj,
                    ),
                    True,
                    None,
                )
                if is_literal
                else (obj, False, format_spec)
                for obj, is_literal, format_spec in merged
            ]

        # if input is a single expression (ie. '{expr}' don't cast
        # source to string.
        if len(result) == 1:
            obj, is_literal, format_spec = result[0]
            if is_literal:
                return obj, auto_arg_index
            if format_spec or isinstance(obj, DeferredFormatString):
                return self.format_field(obj, format_spec), auto_arg_index
            else:
                return obj, auto_arg_index
        else:
            return (
                ''.join(
                    [
                        obj if is_literal else self.format_field(obj, format_spec)
                        for obj, is_literal, format_spec in result
                    ]
                ),
                auto_arg_index,
            )

    def format_partial(self, format_string, **kwargs):
        """Format only fields present in kwargs, preserving unrelated fields
        and unrelated escaped braces (e.g. Jinja2 ``{{ account }}``) verbatim,
        while unescaping escaped placeholders matching kwargs
        (e.g. ``{{now}}`` -> ``{now}``).
        """
        if not kwargs or '{' not in format_string:
            return format_string

        pat = _deferred_pattern(kwargs.keys())
        result = []
        matched = False
        for literal_text, field_name, format_spec, conversion in self.parse(
            format_string
        ):
            if literal_text:
                if result and result[-1][0] == 'literal':
                    result[-1] = ('literal', result[-1][1] + literal_text, None)
                else:
                    result.append(('literal', literal_text, None))

            if field_name is not None:
                root = re.split(r'[.\[|]', field_name, maxsplit=1)[0]
                if root in kwargs:
                    matched = True
                    obj, _ = self.get_field(field_name, (), kwargs)
                    obj = self.convert_field(obj, conversion)
                    result.append(('field', obj, format_spec))
                else:
                    raw = field_name
                    if conversion:
                        raw = f'{raw}!{conversion}'
                    if format_spec:
                        raw = f'{raw}:{format_spec}'
                    result.append(('passthrough', f'{{{raw}}}', None))

        final = []
        for kind, obj, format_spec in result:
            if kind == 'literal':
                if pat.search(obj):
                    matched = True
                    parts = []
                    pos = 0
                    for m in pat.finditer(obj):
                        parts.append(
                            obj[pos:m.start()].replace('{', '{{').replace('}', '}}')
                        )
                        parts.append(m.group(0))
                        pos = m.end()
                    parts.append(obj[pos:].replace('{', '{{').replace('}', '}}'))
                    obj = ''.join(parts)
                else:
                    obj = obj.replace('{', '{{').replace('}', '}}')
            final.append((kind, obj, format_spec))

        if not matched:
            return format_string

        if len(final) == 1:
            kind, obj, format_spec = final[0]
            if kind != 'field':
                return obj
            if format_spec or isinstance(obj, DeferredFormatString):
                return self.format_field(obj, format_spec)
            return obj

        return ''.join(
            self.format_field(obj, format_spec) if kind == 'field' else obj
            for kind, obj, format_spec in final
        )
