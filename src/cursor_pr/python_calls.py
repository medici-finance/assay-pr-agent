"""Locate direct calls to module-level Python functions using the compiler's scope tables."""
import ast
import builtins
import re
from collections import Counter
import symtable
import warnings

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = (*FUNCTIONS, ast.ClassDef)
# The spellings the repository index can look up; other names would only take up room.
LOOKUP_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{2,95}")
EXPRESSIONS_WITH_SCOPES = (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)


def module_bindings(tree):
    """Count lexical module bindings. Skip nested scopes; their global writes are handled below."""
    bindings = Counter()
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, SCOPES):
            bindings[node.name] += 1
            continue
        if isinstance(node, EXPRESSIONS_WITH_SCOPES):
            continue
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            bindings[node.id] += 1
        elif isinstance(node, ast.alias):
            bindings[node.asname or node.name.split(".")[0]] += 1
        elif isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
            bindings[node.name] += 1
        elif isinstance(node, ast.MatchMapping) and node.rest:
            bindings[node.rest] += 1
        pending.extend(ast.iter_child_nodes(node))
    return bindings


def enclosing_parts(node):
    """The parts of a nested scope that the enclosing scope evaluates, as it reaches the node."""
    parts = list(getattr(node, "decorator_list", ()))
    if isinstance(node, (*FUNCTIONS, ast.Lambda)):
        # Defaults are evaluated here even for a generic function.
        parts += [*node.args.defaults, *filter(None, node.args.kw_defaults)]
    elif getattr(node, "type_params", None):
        pass  # a generic class's bases are evaluated in its annotation scope
    elif isinstance(node, ast.ClassDef):
        parts += [*node.bases, *(k.value for k in node.keywords)]
    elif hasattr(node, "generators"):
        parts.append(node.generators[0].iter)
    return parts


def local_calls(data):
    """Return source locations as lookup hints. Dynamic Python dispatch still needs review."""
    return set(call_counts(data))


def call_counts(data):
    """Each caller location, with how many target calls it holds."""
    try:
        text = data.decode("utf-8-sig")
        # Repository source is data: an invalid escape must not print a SyntaxWarning to the job log.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
            table = symtable.symtable(text, "<index>", "exec")
    except (SyntaxError, UnicodeError, ValueError, RecursionError, MemoryError):
        return Counter()  # 3.12's parser raises MemoryError for source nested too deeply
    # A function named like a builtin is left out: any call that runs before its definition,
    # directly or through a helper, reaches the builtin. For any other name such a call
    # fails with NameError, so a call that runs at all reaches this function.
    # The compiler folds identifiers to NFKC (`ｃｈｅｃｋ` is `check`); Git and lookup see the
    # source spelling, so a definition and a call count only as spelled. Encode each line once.
    source = [line.encode() for line in re.split(r"\r\n|\r|\n", text)]
    targets = {node.name for node in tree.body if isinstance(node, FUNCTIONS) and not node.decorator_list
               and LOOKUP_NAME.fullmatch(node.name) and not hasattr(builtins, node.name)
               and spelled_definition(source[node.lineno - 1], node.name)}
    if not targets:
        return Counter()
    bindings = module_bindings(tree)
    targets = {name for name in targets if bindings[name] == 1}
    # Global declarations or assignment expressions can rebind a module name from
    # inside a nested body, a comprehension, or a function's default arguments.
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            targets.difference_update(node.names)
        elif isinstance(node, ast.NamedExpr):
            targets.discard(node.target.id)
        elif isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names):
            return Counter()

    found = Counter()
    scopes = [(tree, table)]
    while scopes and targets:
        scope, symbols = scopes.pop()
        children = {(s.get_name(), s.get_lineno()): s for s in symbols.get_children()}
        names = set(symbols.get_identifiers())
        pending = list(scope.body)
        while pending:
            node = pending.pop()
            if isinstance(node, (*SCOPES, *EXPRESSIONS_WITH_SCOPES, ast.TypeAlias)):
                pending.extend(enclosing_parts(node))
            if isinstance(node, SCOPES):
                child = children.get((node.name, node.lineno))
                if child is not None and not node.type_params:
                    scopes.append((node, child))
                continue
            if isinstance(node, (*EXPRESSIONS_WITH_SCOPES, ast.TypeAlias)):
                continue
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in targets:
                name = node.func.id
                func = node.func
                spelled = source[func.lineno - 1][func.col_offset:func.end_col_offset] \
                    if func.lineno == func.end_lineno else b""
                if name in names and symbols.lookup(name).is_global() and spelled == name.encode():
                    found[name, func.lineno, "caller"] += 1
            pending.extend(ast.iter_child_nodes(node))
    if "\r" not in text:
        return found
    lines = git_lines(text)
    mapped = Counter()
    for (name, line, kind), count in found.items():
        mapped[name, lines[line - 1], kind] += count
    return mapped


def spelled_definition(line, name):
    found = re.match(rb"\s*(?:async\s+)?def\s+([^\s(\[]+)", line)
    return found is not None and found[1] == name.encode()


def git_lines(text):
    """Git's line for each compiler line. The compiler also ends a line at a lone CR; Git does not."""
    result, number = [1], 1
    for match in re.finditer(r"\r\n|\r|\n", text):
        number += match[0] != "\r"
        result.append(number)
    return result
