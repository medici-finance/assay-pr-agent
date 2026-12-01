"""Locate direct calls to module-level Python functions using the compiler's scope tables."""
import ast
import re
from collections import Counter
import symtable
import warnings

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = (*FUNCTIONS, ast.ClassDef)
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
    if getattr(node, "type_params", None):
        return parts  # defaults and bases are then evaluated in an annotation scope
    if isinstance(node, (*FUNCTIONS, ast.Lambda)):
        parts += [*node.args.defaults, *filter(None, node.args.kw_defaults)]
    elif isinstance(node, ast.ClassDef):
        parts += [*node.bases, *(k.value for k in node.keywords)]
    elif hasattr(node, "generators"):
        parts.append(node.generators[0].iter)
    return parts


def local_calls(data):
    """Return source locations as lookup hints. Dynamic Python dispatch still needs review."""
    try:
        text = data.decode("utf-8-sig")
        # Repository source is data: an invalid escape must not print a SyntaxWarning to the job log.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(text)
            table = symtable.symtable(text, "<index>", "exec")
    except (SyntaxError, UnicodeError, ValueError, RecursionError):
        return set()
    # Where each definition ends. Module and class bodies run as the module loads, so a call
    # there before the definition reaches a builtin or another binding, not this function.
    defined = {node.name: (node.end_lineno, node.end_col_offset)
               for node in tree.body if isinstance(node, FUNCTIONS) and not node.decorator_list}
    targets = set(defined)
    if not targets:
        return set()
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
            return set()

    found = set()
    scopes = [(tree, table, True)]
    while scopes and targets:
        scope, symbols, eager = scopes.pop()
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
                    scopes.append((node, child, eager and isinstance(node, ast.ClassDef)))
                continue
            if isinstance(node, (*EXPRESSIONS_WITH_SCOPES, ast.TypeAlias)):
                continue
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in targets:
                name = node.func.id
                if name in names and symbols.lookup(name).is_global() and \
                        (not eager or (node.lineno, node.col_offset) >= defined[name]):
                    found.add((name, node.func.lineno, "caller"))
            pending.extend(ast.iter_child_nodes(node))
    if "\r" not in text:
        return found
    lines = git_lines(text)
    return {(name, lines[line - 1], kind) for name, line, kind in found}


def git_lines(text):
    """Git's line for each compiler line. The compiler also ends a line at a lone CR; Git does not."""
    result, number = [1], 1
    for match in re.finditer(r"\r\n|\r|\n", text):
        number += match[0] != "\r"
        result.append(number)
    return result
