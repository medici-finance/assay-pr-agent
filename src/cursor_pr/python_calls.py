"""Locate direct calls to module-level Python functions using the compiler's scope tables."""
import ast
import builtins
import re
from collections import Counter, defaultdict
import symtable
import sys
import warnings

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
SCOPES = (*FUNCTIONS, ast.ClassDef)
# The spellings the repository index can look up; other names would only take up room.
LOOKUP_NAME = re.compile(r"[A-Za-z_][A-Za-z_0-9]{2,95}")
EXPRESSIONS_WITH_SCOPES = (ast.Lambda, ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)
COMPREHENSIONS = (ast.GeneratorExp, ast.ListComp, ast.SetComp, ast.DictComp)
# The compiler's name for each expression scope's symbol table.
TABLE_NAMES = {ast.Lambda: "lambda", ast.GeneratorExp: "genexpr", ast.ListComp: "listcomp",
               ast.SetComp: "setcomp", ast.DictComp: "dictcomp"}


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


def enclosing_parts(node, eager_annotations):
    """The parts of a nested scope that the enclosing scope evaluates, as it reaches the node."""
    parts = list(getattr(node, "decorator_list", ()))
    if isinstance(node, (*FUNCTIONS, ast.Lambda)):
        # Defaults are evaluated here even for a generic function.
        parts += [*node.args.defaults, *filter(None, node.args.kw_defaults)]
        if eager_annotations and isinstance(node, FUNCTIONS) and not node.type_params:
            # Without `from __future__ import annotations`, annotations run when `def` does.
            arguments = [*node.args.posonlyargs, *node.args.args, node.args.vararg,
                         *node.args.kwonlyargs, node.args.kwarg]
            parts += [a.annotation for a in arguments if a is not None and a.annotation is not None]
            parts += [node.returns] if node.returns is not None else []
    elif getattr(node, "type_params", None):
        pass  # a generic class's bases are evaluated in its annotation scope
    elif isinstance(node, ast.ClassDef):
        parts += [*node.bases, *(k.value for k in node.keywords)]
    elif hasattr(node, "generators"):
        parts.append(node.generators[0].iter)
    return parts


def inner_parts(node):
    """The parts of a function, lambda or comprehension its own scope evaluates."""
    if isinstance(node, ast.Lambda):
        return [node.body]
    if isinstance(node, COMPREHENSIONS):
        first, *rest = node.generators
        values = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
        return [*values, first.target, *first.ifs, *rest]
    return list(node.body)


def scope_kind(scope):
    """'class', 'comprehension' or 'function', for an AST node or its symbol table. Only a
    comprehension's table has the implicit `.0` iterator parameter."""
    if isinstance(scope, symtable.SymbolTable):
        if scope.get_type() == "class":
            return "class"
        return "comprehension" if ".0" in scope.get_identifiers() else "function"
    if isinstance(scope, ast.ClassDef):
        return "class"
    return "comprehension" if isinstance(scope, COMPREHENSIONS) else "function"


def comprehension_targets(node):
    return {name.id for generator in node.generators for name in ast.walk(generator.target)
            if isinstance(name, ast.Name)}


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

    # Python 3.14 (PEP 649) defers annotations unless something reads them.
    eager = sys.version_info < (3, 14) and not any(isinstance(node, ast.ImportFrom) and node.module == "__future__" and
                    any(a.name == "annotations" for a in node.names) for node in tree.body)
    found = Counter()
    scopes = [(tree, table)]
    while scopes and targets:
        scope, symbols = scopes.pop()
        children = defaultdict(list)
        for child in symbols.get_children():
            children[child.get_name(), child.get_lineno()].append(child)
        names = set(symbols.get_identifiers())
        in_function = symbols.get_type() == "function"
        # Each pending node carries the names an enclosing inlined comprehension binds.
        pending = [(node, frozenset()) for node in inner_parts(scope)]
        while pending:
            node, shadowed = pending.pop()
            if isinstance(node, (*SCOPES, *EXPRESSIONS_WITH_SCOPES, ast.TypeAlias)):
                pending.extend((part, shadowed) for part in enclosing_parts(node, eager))
            if isinstance(node, (*SCOPES, *EXPRESSIONS_WITH_SCOPES)):
                key = node.name if isinstance(node, SCOPES) else TABLE_NAMES[type(node)]
                # `def genexpr(x=(i for i in y))` gives two tables the same name and line: keep
                # the ones of this node's kind.
                tables = [t for t in children.get((key, node.lineno), []) if scope_kind(t) == scope_kind(node)]
                if len(tables) == 1 and not getattr(node, "type_params", None):
                    scopes.append((node, tables[0]))
                elif not tables and isinstance(node, COMPREHENSIONS):
                    # Python 3.12 inlines list, set and dict comprehensions into this scope's
                    # table. Their loop targets hide module names inside them.
                    inner = shadowed | comprehension_targets(node)
                    pending.extend((part, inner) for part in inner_parts(node))
                continue  # two scopes on one line cannot be told apart: leave them out
            if isinstance(node, ast.TypeAlias):
                continue
            if isinstance(node, ast.AnnAssign) and (in_function or not eager):
                # A function body never evaluates its variable annotations.
                pending.extend((part, shadowed) for part in (node.target, node.value) if part is not None)
                continue
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in targets \
                    and node.func.id not in shadowed:
                name = node.func.id
                func = node.func
                spelled = source[func.lineno - 1][func.col_offset:func.end_col_offset] \
                    if func.lineno == func.end_lineno else b""
                if name in names and symbols.lookup(name).is_global() and spelled == name.encode():
                    found[name, func.lineno, "caller"] += 1
            pending.extend((child, shadowed) for child in ast.iter_child_nodes(node))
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
