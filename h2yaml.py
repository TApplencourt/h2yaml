# /// script
# requires-python = ">= 3.10"
# dependencies = [
#  "pyyaml",
#  "libclang",
# ]
# ///

__version__ = "0.4.3"

import argparse
import ast
import bisect
import os
import re
import subprocess
import sys
from collections import deque
from collections.abc import Callable, Iterator
from functools import cache, cached_property

import clang.cindex
import yaml

try:
    from yaml import CDumper as Dumper
except ImportError:  # pragma: no cover
    from yaml import Dumper

try:
    import type_enforced
except ModuleNotFoundError:  # pragma: no cover

    class type_enforced:
        def Enforcer(f: Callable):
            return f


#
#   | | _|_ o |  _
#   |_|  |_ | | _>
#
class classproperty(property):
    def __get__(self, owner_self, owner_cls):
        return self.fget(owner_cls)


class PreloadableCache:
    def __init__(self, func):
        self._cached_func = cache(func)
        self._manual_cache = {}

    def preload(self, key, value):
        self._manual_cache[key] = value

    def __call__(self, *args, **kwargs):
        if args in self._manual_cache:
            return self._manual_cache[args]
        return self._cached_func(*args, **kwargs)


def next_non_attribute(cursors):
    for c in cursors:
        if not c.kind.is_attribute():
            return c
    raise AssertionError("No attribute found")  # pragma: no cover


@type_enforced.Enforcer
def h2yaml_warning(c: clang.cindex.Cursor, msg: str):
    print(
        f"h2yaml diagnostic: {c.location}: Warning: {msg}",
        file=sys.stderr,
    )


class SystemIncludes:
    # Our libclang version may differ from the "normal" compiler used by the system.
    # This means we may lack the `isystem` headers that the user expects.
    # We use the `$CC` environment variable and fall back to `cc` if not present
    # We use this compiler to get the system include path
    @classproperty
    def paths(cls):
        cc = os.getenv("CC", "cc")
        cmd = [cc, "-E", "-Wp,-v", "-xc", "/dev/null"]
        try:
            text = subprocess.check_output(
                cmd,
                text=True,
                stderr=subprocess.STDOUT,
            )
        except (subprocess.CalledProcessError, FileNotFoundError):  # pragma: no cover
            print(
                f"h2yaml diagnostic: Warning: {' '.join(cmd)} failed. Default system header will be used",
                file=sys.stderr,
            )
            return []

        # Search paths are the only lines indented by a space.
        return re.findall(r"^ (\S+)", text, re.MULTILINE)


@type_enforced.Enforcer
def check_diagnostic(tu: clang.cindex.TranslationUnit):
    error = False
    for diagnostic in tu.diagnostics:
        print(f"clang diagnostic: {diagnostic}", file=sys.stderr)
        # diagnostic message can contain "error" or "warning"
        error |= "error" in str(diagnostic)
    if error:
        sys.exit(1)


#    _ ___                   _
#   /   |  ._   _|  _       |_   _|_  _  ._   _ o  _  ._
#   \_ _|_ | | (_| (/_ ><   |_ >< |_ (/_ | | _> | (_) | |
#
if e := os.getenv("LIBCLANG_LIBRARY_PATH"):  # pragma: no cover
    clang.cindex.Config.set_library_path(e)

if e := os.getenv("LIBCLANG_LIBRARY_FILE"):  # pragma: no cover
    clang.cindex.Config.set_library_file(e)


def attach_to(target):
    """
    Decorator that attaches a function or descriptor (e.g. property, cached_property)
    to a target class.
    Bind `_FOO` to `target.FOO`

    Example:
        @attach_to(clang.cindex.Cursor)
        @cached_property
        def _my_method(self): ...
    """

    def decorator(obj):
        # Get the name for function(__name__), cached property(func), and property(fget)
        try:
            attr_name = obj.__name__
        except AttributeError:
            source = next(o for c in ("func", "fget") if (o := getattr(obj, c, None)))
            attr_name = source.__name__
        finally:
            attr_name = re.sub(r"^_", "", attr_name)
            setattr(target, attr_name, obj)

        # TypeError: Cannot use cached_property instance without calling __set_name__ on it.
        if hasattr(obj, "__set_name__"):
            obj.__set_name__(target, attr_name)

        return obj

    return decorator


# Ensure libclang is loaded so Cursor.is_null (used by __hash__) is initialized
_ = clang.cindex.conf.lib

# Monkey-patch for missing __hash__ in clang.cindex.Cursor
# See upstream: https://github.com/llvm/llvm-project/pull/132377
# For an unknown reason, `hasattr(clang.cindex.Cursor, "__hash__")` returns True
# so we fall back to using try/except.
try:
    hash(clang.cindex.Cursor())
except TypeError:  # pragma: no cover
    clang.cindex.Cursor.__hash__ = lambda self: self.hash

# Expose potential libclang missing C API, WA arround the lack of versioning
try:
    _ = clang.cindex.Cursor().is_function_inlined
except AttributeError:  # pragma: no cover
    clang.cindex.conf.lib.clang_Cursor_isFunctionInlined.restype = bool
    clang.cindex.conf.lib.clang_Cursor_isFunctionInlined.argtypes = [
        clang.cindex.Cursor
    ]

    @attach_to(clang.cindex.Cursor)
    def _is_function_inlined(self):
        return clang.cindex.conf.lib.clang_Cursor_isFunctionInlined(self)


try:
    _ = clang.config.get_clang_version()
except AttributeError:  # pragma: no cover
    clang.cindex.conf.lib.clang_getClangVersion.restype = clang.cindex._CXString

    @attach_to(clang.cindex.Config)
    def _get_clang_version():
        cx_string = clang.cindex.conf.lib.clang_getClangVersion()
        return str(clang.cindex.conf.lib.clang_getCString(cx_string))


def find_cursors(cursor, kind, depth=-1, include_root=False):
    if include_root and (kind == "*" or cursor.kind == kind):
        yield cursor

    if depth == 0:
        return

    for child in cursor.get_interesting_children():
        yield from find_cursors(child, kind, depth - 1, include_root=True)


@attach_to(clang.cindex.SourceLocation)
@property
def _is_in_interesting_header(self):
    # Skip Macro
    if not self.file:
        return False

    # Note: This function uses the global variable PATTERN_INTERESTING_HEADER.
    include_builtin_headers, pattern = PATTERN_INTERESTING_HEADER
    basename = os.path.basename(self.file.name)

    # Skip system headers and standard library headers if required
    if not (include_builtin_headers) and (
        self.is_in_system_header
        or any(basename.startswith(s) for s in ["std", "__std"])
    ):
        return False

    # Apply user-defined white-list pattern
    return re.search(pattern, basename)


@cache
@type_enforced.Enforcer
def _get_macro_instantiation_interval(tu: clang.cindex.TranslationUnit):
    l = []
    for c in find_cursors(tu.cursor, clang.cindex.CursorKind.MACRO_INSTANTIATION, 1):
        ext_s, ext_e = c.extent.start, c.extent.end
        assert ext_s.file.name == ext_e.file.name
        bisect.insort(
            l,
            (ext_s.offset, ext_e.offset),
        )
    return l


@attach_to(clang.cindex.Cursor)
@cached_property
def _is_macro_expansion(self):
    """Return True if this Cursor was produced by macro expansion."""
    l = _get_macro_instantiation_interval(self.translation_unit)
    if not l:
        return False

    idx = bisect.bisect(l, (self.extent.start.offset, 0))
    if idx == len(l):
        # My begin is greater than the end of the last macro.
        # All good, no overlap
        return not (self.extent.start.offset > l[-1][1])

    # My end is lower than the next macro start
    # All good, no overlap
    return not (self.extent.end.offset < l[idx][0])


@attach_to(clang.cindex.Cursor)
def _is_anonymous2(self):
    def is_in_usr(targets):
        return any(t in self.get_usr() for t in targets)

    match self.kind:
        case clang.cindex.CursorKind.PARM_DECL:
            # `is_anonymous()` returns True for `double a` in `void (*a5)(double a, int);`.
            # We no longer use `not spelling` trick to due to a libclang quirk:
            # In `(*a6)(a6_t)`, the spelling of `a6_t` will be `a6_t` instead of None.
            return not self.get_usr()
        case clang.cindex.CursorKind.FIELD_DECL:
            # - Unnamed structs have "anonymous ..." in `spelling`, and `is_anonymous()` returns True.
            # - Named structs within unions: `is_anonymous()` returns True.
            # - Unnamed bitfields: `is_anonymous()` returns False, but `spelling` is empty.
            return not self.spelling or "(anonymous at" in self.spelling
        case clang.cindex.CursorKind.ENUM_DECL:
            # Fix for `struct S2 { enum { H0 } a; }` where `is_anonymous()` returns False for the enum.
            # Fortunately, Clang uses `@EA@` and `@Ea@` in the USR for anonymous enums.
            # (Though I never saw `@Ea@`...)
            return self.is_anonymous() or is_in_usr(["@EA@", "@Ea@"])
        case clang.cindex.CursorKind.STRUCT_DECL:
            # Fix for `typedef struct { int a; } A9_t;`, where `is_anonymous()` returns False for the struct.
            # Fortunately, Clang uses `@SA@` and `@Sa@` in the USR for anonymous structs.
            return self.is_anonymous() or is_in_usr(["@SA@", "@Sa@"])
        case _:
            return self.is_anonymous()


@attach_to(clang.cindex.Cursor)
def _is_forward_declaration(self):
    # Workaround for a libclang quirk:
    # Typedefs referring to forward-declared structs may appear as if they point to the final definition.
    # As a fallback, we check if this typedef was already seen earlier in the parsing phase.
    if self.kind == clang.cindex.CursorKind.TYPEDEF_DECL:
        return any(self.spelling == d["name"] for d in DECLARATIONS["typedefs"])

    # https://joshpeterson.github.io/blog/2017/identifying-a-forward-declaration-with-libclang/
    # Need two tests, as cursors cannot be compared to None
    return self.get_definition() is None or self.get_definition() != self


@cache
@type_enforced.Enforcer
def _all_enums_in_param(c: clang.cindex.Cursor):
    assert c.kind == clang.cindex.CursorKind.TRANSLATION_UNIT

    return {
        enum
        for param in find_cursors(c, clang.cindex.CursorKind.PARM_DECL)
        for enum in find_cursors(param, clang.cindex.CursorKind.ENUM_DECL)
    }


@attach_to(clang.cindex.Cursor)
def _is_in_function_decl(self, origin=None):
    if origin is None:
        origin = self

    match self.kind:
        case clang.cindex.CursorKind.FUNCTION_DECL:
            return True
        # One more libclang quirk,
        # In case of `void (*foo)( enum { H0 } );`,
        # the parent of `enum` is directly the `TRANSLATION_UNIT`...
        #   So we need parse all the ENUM_DECL in PARAM_DECL and try to find ourself.
        case clang.cindex.CursorKind.TRANSLATION_UNIT:
            return origin in _all_enums_in_param(self)
        case _:
            return self.lexical_parent.is_in_function_decl(origin)


@PreloadableCache
def _file_bytes(filename):
    with open(filename, "rb") as f:
        return f.read()


@attach_to(clang.cindex.Cursor)
@property
def extent_text(self):
    def string_to_cast_format(str_):
        # Remove all space
        str_ = str_.replace(" ", "")
        # Add space after comma
        str_ = re.sub(r",\s*", ", ", str_)
        # Sanitize hex
        str_ = re.sub(
            r"0[xX]0*([0-9A-Fa-f]+)", lambda m: "0x" + m.group(1).lower(), str_
        )
        # Add spaces between <<, +, -. Negative look behind to avoid `-1` to match
        str_ = re.sub(r"(?<!^)\s*(<<|\+|-)\s*", r" \1 ", str_)
        # Delete useless enclosing parenthesis
        str_ = re.sub(r"^\((.*)\)$", r"\1", str_)
        return str_

    ext_s, ext_e = self.extent.start, self.extent.end
    assert ext_s.file.name == ext_e.file.name

    bytes_ = _file_bytes(self.location.file.name)

    str_ = bytes_[ext_s.offset : ext_e.offset].decode("utf-8")
    if COMPAT_CAST_TO_YAML:
        str_ = string_to_cast_format(str_)
    return str_


@attach_to(clang.cindex.Cursor)
def _get_interesting_children(self):
    for c in self.get_children():
        if c.location.is_in_interesting_header:
            yield c


#    _                 __                         _
#   |_) _. ._ _  _    (_ _|_  _  ._ _.  _   _    /  |  _.  _  _
#   |  (_| | _> (/_   __) |_ (_) | (_| (_| (/_   \_ | (_| _> _>
#                                       _|
@type_enforced.Enforcer
def parse_storage_class(c: clang.cindex.Cursor) -> dict:
    match sc := c.storage_class:
        case clang.cindex.StorageClass.EXTERN:
            return {"storage": "extern"}
        case clang.cindex.StorageClass.STATIC:
            return {"storage": "static"}
        case clang.cindex.StorageClass.NONE:
            return {}
        case _:  # pragma: no cover
            raise NotImplementedError(f"parse_storage_class: {sc}")


#    _                ___
#   |_) _. ._ _  _     |    ._   _
#   |  (_| | _> (/_    | \/ |_) (/_
#                        /  |
THAPI_types = {
    clang.cindex.TypeKind.VOID: "void",
    clang.cindex.TypeKind.FLOAT: "float",
    clang.cindex.TypeKind.DOUBLE: "float",
    clang.cindex.TypeKind.LONGDOUBLE: "float",
    clang.cindex.TypeKind.INT: "int",
    clang.cindex.TypeKind.UINT: "int",
    clang.cindex.TypeKind.SHORT: "int",
    clang.cindex.TypeKind.USHORT: "int",
    clang.cindex.TypeKind.LONG: "int",
    clang.cindex.TypeKind.ULONG: "int",
    clang.cindex.TypeKind.LONGLONG: "int",
    clang.cindex.TypeKind.ULONGLONG: "int",
    clang.cindex.TypeKind.CHAR_U: "char",
    clang.cindex.TypeKind.UCHAR: "char",
    clang.cindex.TypeKind.CHAR_S: "char",
    clang.cindex.TypeKind.SCHAR: "char",
    clang.cindex.TypeKind.BOOL: "bool",
}


@type_enforced.Enforcer
def parse_function_proto_type(t: clang.cindex.Type, cursors: Iterator) -> dict:
    # https://stackoverflow.com/questions/79356416/how-can-i-get-the-argument-names-of-a-function-types-argument-list
    def parse_parm_type(i, t: clang.cindex.Type, cursors: Iterator):
        c = next_non_attribute(cursors)
        d_type = {"type": parse_type(t, c.get_interesting_children())}

        match (c.is_anonymous2(), CANONICALIZATION):
            case (True, False):
                return d_type
            case (True, True):
                return {"name": f"_arg{i}"} | d_type
            case (False, _):
                # Skip TYPE_REF cursors (e.g., "struct a" in "struct a b") to
                # reach the actual parameter name cursor ("b").
                if (
                    c.kind == clang.cindex.CursorKind.TYPE_REF
                ):  # pragma: if libclang<22: no cover
                    c = next_non_attribute(cursors)
                return {"name": c.spelling} | d_type
            case _:  # pragma: no cover
                raise NotImplementedError(f"parse_parm_type: {t}")

    d = {
        "type": parse_type(t.get_result(), cursors),
        "params": [
            parse_parm_type(i, _t, cursors) for i, _t in enumerate(t.argument_types())
        ],
    }

    if t.is_function_variadic():
        d["var_args"] = True
    return d


@type_enforced.Enforcer
def parse_function_noproto_type(t: clang.cindex.Type, cursors: Iterator) -> dict:
    return {
        "type": parse_type(t.get_result(), cursors),
    }


@type_enforced.Enforcer
def parse_type(t: clang.cindex.Type, cursors: Iterator) -> dict:
    d_qualified = {}
    if t.is_const_qualified():
        d_qualified["const"] = True
    if t.is_volatile_qualified():
        d_qualified["volatile"] = True
    if t.is_restrict_qualified():
        d_qualified["restrict"] = True

    match k := t.kind:
        case _ if kind := THAPI_types.get(k):
            names = [s for s in t.spelling.split() if s not in d_qualified]
            # Hack to mimic old ruby parser, remove when not needed anymore
            if COMPAT_CAST_TO_YAML and kind == "int" and "int" not in names:
                names.append("int")
            return {"kind": kind, "name": " ".join(names)} | d_qualified
        case clang.cindex.TypeKind.POINTER:
            return {
                "kind": "pointer",
                "type": parse_type(t.get_pointee(), cursors),
            } | d_qualified
        case clang.cindex.TypeKind.ELABORATED:  # pragma: if libclang>=22: no cover
            # Move the cursors to keep it in sync which children
            next_non_attribute(cursors)
            decl = t.get_declaration()
            return parse_decl(decl) | d_qualified
        case clang.cindex.TypeKind.RECORD:
            return parse_decl(t.get_declaration()) | d_qualified
        case clang.cindex.TypeKind.CONSTANTARRAY:
            d = {"kind": "array", "type": parse_type(t.element_type, cursors)}

            if COMPAT_CAST_TO_YAML and (c := next(cursors, None)):
                assert c.kind != clang.cindex.CursorKind.PARM_DECL
                d["length"] = c.extent_text
            else:
                d["length"] = t.element_count

            return d | d_qualified

        case clang.cindex.TypeKind.VECTOR | clang.cindex.TypeKind.EXTVECTOR:
            # GCC vector_size / clang ext_vector_type. The element type has no
            # child cursor: resolve a named one through its declaration.
            e = t.element_type
            decl = e.get_declaration()
            return {
                "kind": "vector",
                "type": parse_decl(decl)
                if decl.kind.is_declaration()
                else parse_type(e, iter(())),
                "length": t.element_count,
            } | d_qualified
        case clang.cindex.TypeKind.INCOMPLETEARRAY:
            return {
                "kind": "array",
                "type": parse_type(t.element_type, cursors),
            } | d_qualified
        case clang.cindex.TypeKind.FUNCTIONPROTO:
            return {"kind": "function"} | parse_function_proto_type(t, cursors)
        case clang.cindex.TypeKind.FUNCTIONNOPROTO:
            return {"kind": "function"} | parse_function_noproto_type(t, cursors)
        case (
            clang.cindex.TypeKind.TYPEDEF | clang.cindex.TypeKind.ENUM
        ):  # pragma: if libclang<22: no cover
            c = next_non_attribute(cursors)
            return parse_decl(c) | d_qualified
        case _:  # pragma: no cover
            raise NotImplementedError(f"parse_type: {k}")


#
#   |\/|  _.  _ ._ _   _
#   |  | (_| (_ | (_) _>
#
# The value of an object-like macro whose body is an integer constant
# expression: integer literals (C suffixes and octal allowed), earlier such
# macros, parentheses, and the arithmetic and bitwise operators.
_C_INTEGER_SUFFIX = re.compile(r"\b(0[xX][0-9a-fA-F]+|\d+)[uUlL]+\b")
_C_OCTAL = re.compile(r"\b0([0-7]+)\b")
_BINARY_OPERATORS = {
    ast.Add: lambda a, b: a + b,
    ast.Sub: lambda a, b: a - b,
    ast.Mult: lambda a, b: a * b,
    ast.FloorDiv: lambda a, b: int(a / b),  # C rounds toward zero
    ast.Mod: lambda a, b: a - b * int(a / b),
    ast.LShift: lambda a, b: a << b,
    ast.RShift: lambda a, b: a >> b,
    ast.BitOr: lambda a, b: a | b,
    ast.BitAnd: lambda a, b: a & b,
    ast.BitXor: lambda a, b: a ^ b,
}
_UNARY_OPERATORS = {
    ast.USub: lambda a: -a,
    ast.UAdd: lambda a: a,
    ast.Invert: lambda a: ~a,
}


def eval_macro_expression(node: ast.AST, values: dict) -> int:
    match node:
        case ast.Expression(body=body):
            return eval_macro_expression(body, values)
        case ast.Constant(value=value) if type(value) is int:
            return value
        case ast.Name(id=name) if name in values:
            return values[name]
        case ast.UnaryOp(op=op, operand=operand) if type(op) in _UNARY_OPERATORS:
            return _UNARY_OPERATORS[type(op)](eval_macro_expression(operand, values))
        case ast.BinOp(left=left, op=op, right=right) if type(op) in _BINARY_OPERATORS:
            return _BINARY_OPERATORS[type(op)](
                eval_macro_expression(left, values),
                eval_macro_expression(right, values),
            )
    raise ValueError(f"not an integer constant expression: {ast.dump(node)}")


def parse_macro_definition(c: clang.cindex.Cursor):
    tokens = list(c.get_tokens())
    # An empty macro, or a function-like one: its `(` touches its name.
    if len(tokens) < 2 or (
        tokens[1].spelling == "("
        and tokens[1].extent.start.column == tokens[0].extent.end.column
    ):
        return
    expr = " ".join(t.spelling for t in tokens[1:])
    expr = _C_OCTAL.sub(r"0o\1", _C_INTEGER_SUFFIX.sub(r"\1", expr))
    try:
        value = eval_macro_expression(
            ast.parse(expr.replace("/", "//"), mode="eval"), MACRO_VALUES
        )
    except (ValueError, SyntaxError, ZeroDivisionError):
        return
    MACRO_VALUES[c.spelling] = value
    DECLARATIONS["macros"].append({"name": c.spelling, "value": value})


#    _                 _
#   |_) _. ._ _  _    | \  _   _ |
#   |  (_| | _> (/_   |_/ (/_ (_ |
#
@type_enforced.Enforcer
def parse_decl(c: clang.cindex.Cursor) -> dict | None:
    match k := c.kind:
        case clang.cindex.CursorKind.STRUCT_DECL:
            return {"kind": "struct"} | parse_struct_decl(c)
        case clang.cindex.CursorKind.UNION_DECL:
            return {"kind": "union"} | parse_union_decl(c)
        case clang.cindex.CursorKind.ENUM_DECL:
            return {"kind": "enum"} | parse_enum_decl(c)
        case clang.cindex.CursorKind.TYPEDEF_DECL:
            return {"kind": "custom_type"} | parse_typedef_decl(c)
        case clang.cindex.CursorKind.TYPE_REF:  # pragma: if libclang<22: no cover
            return parse_decl(c.referenced)
        case clang.cindex.CursorKind.FUNCTION_DECL:
            return parse_function_decl(c)
        case clang.cindex.CursorKind.VAR_DECL:
            return parse_var_decl(c)
        case clang.cindex.CursorKind.MACRO_DEFINITION:
            if MACROS:
                parse_macro_definition(c)
            return
        case (
            clang.cindex.CursorKind.MACRO_INSTANTIATION
            | clang.cindex.CursorKind.INCLUSION_DIRECTIVE
        ):
            return
        case clang.cindex.CursorKind.UNEXPOSED_DECL:
            # UNEXPOSED_DECL without children are empty declarations (e.g., extra `;`)
            if not list(c.get_children()):
                return
            raise NotImplementedError(f"parse_decl: {k}")  # pragma: no cover
        case _:  # pragma: no cover
            raise NotImplementedError(f"parse_decl: {k}")


#   ___                    _    _
#    |    ._   _   _|  _ _|_   | \  _   _ |
#    | \/ |_) (/_ (_| (/_ |    |_/ (/_ (_ |
#      /  |
# `cursors` is an iterator, so impossible to cache
@cache
@type_enforced.Enforcer
def parse_typedef_decl(c: clang.cindex.Cursor) -> dict:
    d_name = {"name": c.spelling}
    # Only call `underlying_typedef_type` if we are interested by the header
    if not (c.is_forward_declaration()) and c.location.is_in_interesting_header:
        d_type = {
            "type": parse_type(c.underlying_typedef_type, c.get_interesting_children())
        }
        DECLARATIONS["typedefs"].append(d_name | d_type)
    return d_name


#                 _
#   \  / _. ._   | \  _   _ |
#    \/ (_| |    |_/ (/_ (_ |
#
@type_enforced.Enforcer
def parse_var_decl(c: clang.cindex.Cursor) -> None:
    # Assume all INCOMPLETEARRAY types will eventually be completed.
    # This is safe because libclang treats `a[]` as a
    # "tentative array definition assumed to have one element".
    # As a result, such arrays will be also parsed as `CONSTANTARRAY`.
    if c.type.kind == clang.cindex.TypeKind.INCOMPLETEARRAY:
        return

    d = {
        "name": c.spelling,
        "type": parse_type(c.type, c.get_interesting_children()),
    } | parse_storage_class(c)

    match c.type.kind:
        case _ if THAPI_types.get(c.type.kind):
            kind_target = "*"
        case clang.cindex.TypeKind.CONSTANTARRAY:
            kind_target = clang.cindex.CursorKind.INIT_LIST_EXPR
        case (
            clang.cindex.TypeKind.ELABORATED
            | clang.cindex.TypeKind.POINTER
            | clang.cindex.TypeKind.TYPEDEF
            | clang.cindex.TypeKind.RECORD
        ):
            kind_target = clang.cindex.CursorKind.UNEXPOSED_EXPR
        case _:  # pragma: no cover
            raise NotImplementedError(f"parse_var_decl: {c.type.kind}")

    if c2 := next(find_cursors(c, kind_target), None):
        d["init"] = c2.extent_text

    DECLARATIONS["declarations"].append(d)


#    _                            _
#   |_    ._   _ _|_ o  _  ._    | \  _   _ |
#   | |_| | | (_  |_ | (_) | |   |_/ (/_ (_ |
#
@type_enforced.Enforcer
def parse_function_decl(c: clang.cindex.Cursor) -> dict | None:
    if c.is_definition():
        h2yaml_warning(
            c, f"`{c.spelling}` is a function definition and will be ignored."
        )
        return {}

    d = {"name": c.spelling} | parse_storage_class(c)

    if c.is_function_inlined():
        d["inline"] = True

    match t := c.type.kind:
        case clang.cindex.TypeKind.FUNCTIONNOPROTO:
            h2yaml_warning(
                c,
                f"`{c.spelling}` defines a function with no parameters, consider specifying `void`.",
            )
            d |= parse_function_noproto_type(c.type, c.get_interesting_children())
        case clang.cindex.TypeKind.FUNCTIONPROTO:
            d |= parse_function_proto_type(c.type, c.get_interesting_children())
        case _:  # pragma: no cover
            raise NotImplementedError(f"parse_function_decl: {t}")

    DECLARATIONS["functions"].append(d)


#                          __                    _
#   | | ._  o  _  ._      (_ _|_ ._     _ _|_   | \  _   _ |
#   |_| | | | (_) | | o   __) |_ | |_| (_  |_   |_/ (/_ (_ |
#                     /
# `typedef struct|union|enum` will recurse twice into this function:
# - One for typedef `TYPEDEF_DECL.underlying_typedef_type`
# - and one for `STRUCT_DECL`
# so we cache to avoid appending twice to DECLARATIONS['structs']
# We also take special care of self referential data-structure


@type_enforced.Enforcer
def _parse_struct_union_decl(name_decl: str, c: clang.cindex.Cursor) -> dict:
    # Note: This function uses the global variable CACHE_STRUCT_UNION_DECL_REC.

    def parse_field_decl(c: clang.cindex.Cursor):
        assert c.kind == clang.cindex.CursorKind.FIELD_DECL
        d = {"type": parse_type(c.type, c.get_interesting_children())}
        if c.is_bitfield():
            d["num_bits"] = c.get_bitfield_width()
        if c.is_anonymous2():
            return d
        return {"name": c.spelling} | d

    d_name = {"name": c.spelling}
    # Self referential data-type
    if c in CACHE_STRUCT_UNION_DECL_REC:
        return d_name

    if c.is_forward_declaration():
        return d_name

    fields = (f for f in c.type.get_fields() if f.location.is_in_interesting_header)

    # Handle possible self-referential data-structure
    CACHE_STRUCT_UNION_DECL_REC.append(c)

    members = [parse_field_decl(f) for f in fields]

    CACHE_STRUCT_UNION_DECL_REC.pop()

    if not members:
        return d_name

    d_members = {"members": members}
    # Hoisting
    if c.is_anonymous2():
        return d_members
    DECLARATIONS[name_decl].append(d_name | d_members)
    return d_name


@cache
@type_enforced.Enforcer
def parse_struct_decl(c: clang.cindex.Cursor) -> dict:
    return _parse_struct_union_decl("structs", c)


@cache
@type_enforced.Enforcer
def parse_union_decl(c: clang.cindex.Cursor) -> dict:
    return _parse_struct_union_decl("unions", c)


#    _                  _
#   |_ ._      ._ _    | \  _   _ |
#   |_ | | |_| | | |   |_/ (/_ (_ |
#


@cache
@type_enforced.Enforcer
def parse_enum_decl(c: clang.cindex.Cursor) -> dict:
    def parse_enum_constant_del(c: clang.cindex.Cursor):
        assert c.kind == clang.cindex.CursorKind.ENUM_CONSTANT_DECL

        d_name = {"name": c.spelling}

        # If inside a macro, fall back to enum value
        if not COMPAT_CAST_TO_YAML and c.is_macro_expansion:
            return d_name | {"val": c.enum_value}

        child = next(c.get_children(), None)
        # Nothing right to `=` sign
        if not child:
            return d_name
        # All good, print the text
        return d_name | {"val": child.extent_text}

    d_members = {
        "members": [parse_enum_constant_del(f) for f in c.get_interesting_children()]
    }
    d_name = {"name": c.spelling} if not c.is_anonymous2() else {}

    # Hoisting Rule:
    # - Always inline enums declared in function parameters
    # - Always hoist named enums
    # - Hoist anonymous enums that are at the top level
    # - Finally, inline the rest (of anonymous enums)
    if c.is_in_function_decl():
        return d_name | d_members

    if not (c.is_anonymous2()):
        DECLARATIONS["enums"].append(d_name | d_members)
        return d_name

    # Anonymous enums at the top level should be hoisted.
    # Some false positives may occur: for example, the enum in `typedef enum { } _t`
    # will have its parent as the TRANSLATION_UNIT.
    # Fortunately (?), the `is_anonymous` function will return False in that case.
    if (
        c.lexical_parent.kind == clang.cindex.CursorKind.TRANSLATION_UNIT
        and c.is_anonymous()
    ):
        DECLARATIONS["enums"].append(d_members)

    return d_members


#   ___
#    | ._ _. ._   _ |  _. _|_ o  _  ._    | | ._  o _|_
#    | | (_| | | _> | (_|  |_ | (_) | |   |_| | | |  |_
#
def parse_translation_unit(
    t: clang.cindex.Cursor, pattern, canonicalization, compat_cast_to_yaml, macros=False
):
    assert t.kind == clang.cindex.CursorKind.TRANSLATION_UNIT

    # We need to set some global variable
    global DECLARATIONS
    DECLARATIONS = {
        k: []
        for k in (
            "structs",
            "unions",
            "typedefs",
            "declarations",
            "functions",
            "enums",
            "macros",
        )
    }

    # Struct and Union can be self-referential,
    # so we need to track them to avoid recursion problem
    global CACHE_STRUCT_UNION_DECL_REC
    CACHE_STRUCT_UNION_DECL_REC = deque()

    # PATTERN_INTERESTING_HEADER is used in `is_in_interesting_header`
    # to filter out list of header to parse
    global PATTERN_INTERESTING_HEADER
    PATTERN_INTERESTING_HEADER = pattern

    # CANONICALIZATION is checked to set name if anonnymous
    global CANONICALIZATION
    CANONICALIZATION = canonicalization

    global COMPAT_CAST_TO_YAML
    COMPAT_CAST_TO_YAML = compat_cast_to_yaml

    # MACROS is checked to give the value of the integer macros
    global MACROS, MACRO_VALUES
    MACROS = macros
    MACRO_VALUES = {}

    for c in t.get_interesting_children():
        # Warning: will modify `DECLARATIONS` global variable
        parse_decl(c)

    assert len(CACHE_STRUCT_UNION_DECL_REC) == 0
    return {k: v for k, v in DECLARATIONS.items() if v}


#
#   |\/|  _. o ._
#   |  | (_| | | |
#
def h2yaml(
    file,
    *,
    clang_args=None,
    unsaved_files=None,
    pattern=".*",
    canonicalization=False,
    compat_cast_to_yaml=False,
    include_builtin_headers=False,
    macros=False,
):
    if file == "-":
        data = sys.stdin.buffer.read()
        _file_bytes.preload(("<stdin>",), data)
        unsaved_files = [("<stdin>", data)]

    args = clang_args or []
    args.extend(f"-isystem{p}" for p in SystemIncludes.paths)

    tu = clang.cindex.Index.create().parse(
        file,
        args=args,
        unsaved_files=unsaved_files,
        options=clang.cindex.TranslationUnit.PARSE_DETAILED_PROCESSING_RECORD,
    )
    check_diagnostic(tu)
    decls = parse_translation_unit(
        tu.cursor,
        [include_builtin_headers, pattern],
        canonicalization,
        compat_cast_to_yaml,
        macros,
    )
    return yaml.dump(decls, Dumper=Dumper)


def split_clang_args(argv):
    """
    Extracts -Wc,foo style options into clang_args,
    handling -Wc,--startgroup ... -Wc,--endgroup as well.
    Returns: (filtered_argv, clang_args)
    """
    d = {"filtered_argv": [], "clang_argv": []}
    inside_group = False
    token = "-Wc,"
    for arg in argv:
        match arg.split(token):
            case [n]:  # nothing after -Wc,
                d["clang_argv" if inside_group else "filtered_argv"].append(n)
            case [n, "--startgroup"]:
                inside_group = True
            case [n, "--endgroup"]:
                inside_group = False
            case [n, *rest]:
                d["clang_argv"].extend(rest)
    return d


def parse_args(argv):
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )

    parser.add_argument(
        "--clang-version",
        action="version",
        version=clang.cindex.Config.get_clang_version(),
    )

    parser.add_argument(
        "--filter-header",
        dest="pattern",
        default=".*",
        metavar="REGEX",
        help="Only process headers matching the regex (default: .*).",
    )

    parser.add_argument(
        "--include-builtin-headers",
        action="store_true",
        help="Include system and library headers",
    )

    parser.add_argument(
        "-c",
        "--canonicalization",
        action="store_true",
        help="Assign names to anonymous arguments.",
    )
    parser.add_argument(
        "--compat-cast-to-yaml",
        action="store_true",
        help="Mimic cast-to-yaml output",
    )

    parser.add_argument(
        "--macros",
        action="store_true",
        help="Give the value of each object-like macro that is an integer constant expression.",
    )

    parser.add_argument("file", help="File to process or '-' for stdin")

    d = split_clang_args(argv)

    args = parser.parse_args(d["filtered_argv"])
    args.clang_args = d["clang_argv"]
    return args


# Main function used by `h2yaml` binary generated by pyproject.toml
def main(args=sys.argv[1:]):
    parsed_args = parse_args(args)
    yml = h2yaml(**vars(parsed_args))
    print(yml, end="")


if __name__ == "__main__":  # pragma: no cover
    main()
