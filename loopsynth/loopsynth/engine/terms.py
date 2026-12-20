import itertools
import re

ABSTRACT = re.compile(r"\b(sum|old|entry)\(\s*([A-Za-z_][A-Za-z0-9_.\[\]]*)\s*\)")
PLACEHOLDER = re.compile(r"\b(sum|old|entry)__([A-Za-z0-9_]+?)__end\b")
LOGICAL = ("&&", "||", "=>", "\\forall", "forall", "exists")
COMPARISONS = ("<=", ">=", "==", "!=", "<", ">")
UNIVERSAL = re.compile(r"^\\?forall\s+([A-Za-z_]\w*)\s*:\s*([\w\[\]]+)\s*;\s*(.+)$", re.S)
INTEGER_TYPE = re.compile(r"^u?int\d*$")
LOOP_INDEX = re.compile(r"^(?:Guard|Update)\(+\s*([A-Za-z_]\w*)\s*(?:<=|<|!=|>=|>|\+\+|--|\+=|-=)")


def _escape(path):
    return path.replace(".", "_dot_").replace("[", "_lb_").replace("]", "_rb_")


def _unescape(path):
    return path.replace("_dot_", ".").replace("_lb_", "[").replace("_rb_", "]")


def encode(text):
    """
    Hide aggregate and two-state terms behind plain identifiers.

    The mutation engine's grammar has no rule for sum(...), old(...) or
    entry(...), so a postcondition containing one would be dropped before any
    strategy saw it. As identifiers they survive parsing and mutation, and
    decode() restores them afterwards.
    """
    return ABSTRACT.sub(lambda m: f"{m.group(1)}__{_escape(m.group(2))}__end", text or "")


def decode(text):
    return PLACEHOLDER.sub(lambda m: f"{m.group(1)}({_unescape(m.group(2))})", text or "")


def _strip(text):
    text = (text or "").strip().rstrip(";").strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for position, character in enumerate(text):
            depth += character == "("
            depth -= character == ")"
            if depth == 0 and position < len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


def split_comparison(text):
    """Split A op B at its only top-level comparison, or return None."""
    text = _strip(text)
    if any(token in text for token in LOGICAL):
        return None
    depth = 0
    found = []
    position = 0
    while position < len(text):
        character = text[position]
        if character in "([":
            depth += 1
        elif character in ")]":
            depth -= 1
        elif depth == 0:
            for op in COMPARISONS:
                if text.startswith(op, position):
                    found.append((position, op))
                    position += len(op) - 1
                    break
        position += 1
    if len(found) != 1:
        return None
    position, op = found[0]
    left, right = _strip(text[:position]), _strip(text[position + len(op):])
    if not left or not right:
        return None
    return left, op, right


def _key(term):
    return re.sub(r"\s+", "", term)


class Facts:
    """Equalities and bounds between contract-level terms."""

    def __init__(self, facts):
        self.parent = {}
        self.text = {}
        self.upper = {}
        self.lower = {}
        for fact in facts or []:
            parts = split_comparison(fact)
            if parts is None:
                continue
            left, op, right = parts
            if op == "==":
                self._union(left, right)
            elif op in ("<=", "<"):
                self._bound(self.upper, left, right)
            elif op in (">=", ">"):
                self._bound(self.lower, left, right)

    def _find(self, term):
        key = _key(term)
        self.text.setdefault(key, term)
        self.parent.setdefault(key, key)
        while self.parent[key] != key:
            self.parent[key] = self.parent[self.parent[key]]
            key = self.parent[key]
        return key

    def _union(self, a, b):
        ra, rb = self._find(a), self._find(b)
        if ra != rb:
            self.parent[rb] = ra

    def _bound(self, table, term, limit):
        self._find(term)
        table.setdefault(_key(term), set()).add(limit)

    def known(self, term):
        return _key(term) in self.parent

    def same_as(self, term):
        root = self._find(term)
        return [self.text[k] for k in self.parent if self._find(k) == root and k != _key(term)]

    def bounds(self, term, table):
        root = self._find(term)
        out = set()
        for key, limits in table.items():
            if self._find(key) == root:
                out |= limits
        return out


def substitute_globals(relations, facts):
    """
    Variable Substitution as in Table II.

    A loop relation ties a loop-local value to a contract-level term, as
    sumShares <= sum(shares) does. Wherever the contract states that term equal
    to, or bounded by, something else, the local value is put in its place: the
    loop-local variable inherits the global bound, and an equality is relaxed to
    the bound it implies.
    """
    table = Facts(facts)
    out = []
    seen = set()

    def emit(text):
        key = _key(text)
        if key not in seen:
            seen.add(key)
            out.append(text)

    for relation in relations or []:
        parts = split_comparison(relation)
        if parts is None:
            continue
        left, op, right = parts
        for local, rel, term in ((left, op, right), (right, _mirror(op), left)):
            if not table.known(term) or table.known(local):
                continue
            if rel in ("<=", "<", "=="):
                for other in table.same_as(term):
                    emit(f"{local} <= {other}")
                for limit in sorted(table.bounds(term, table.upper)):
                    emit(f"{local} <= {limit}")
            if rel in (">=", ">", "=="):
                for other in table.same_as(term):
                    emit(f"{local} >= {other}")
                for limit in sorted(table.bounds(term, table.lower)):
                    emit(f"{local} >= {limit}")
    return out


def _mirror(op):
    return {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}[op]


def loop_indices(postconditions):
    """The loop counters named by the Guard and Update facts of a method."""
    found = []
    for line in postconditions or []:
        match = LOOP_INDEX.match((line or "").strip())
        if match and match.group(1) not in found:
            found.append(match.group(1))
    return found


def _universal(text):
    binders = []
    body = _strip(text)
    match = UNIVERSAL.match(body)
    while match:
        binders.append((match.group(1), match.group(2)))
        body = _strip(match.group(3))
        match = UNIVERSAL.match(body)
    return binders, body


def element_terms(texts, indices):
    """Terms such as payees[i] that read an array at a loop counter."""
    if not indices:
        return []
    pattern = re.compile(
        r"\b([A-Za-z_][\w.]*)\[\s*(" + "|".join(map(re.escape, indices)) + r")\s*\]"
    )
    found = []
    for text in texts or []:
        for match in pattern.finditer(text or ""):
            term = f"{match.group(1)}[{match.group(2)}]"
            if term not in found:
                found.append(term)
    return found


def instantiate_quantifiers(texts, indices, elements=()):
    """
    Quantifier Instantiation as in Table II.

    A universal fact over integer positions, such as
    forall j : uint ; j < payees.length ==> shares[payees[j]] > 0, is
    instantiated at the counter of each loop in the method, which gives a
    quantifier-free candidate the loop invariant can carry. The guard of the
    fact stays in place, so the instance still holds when the counter has run
    past the end. A binder of another type, such as an address, is instead
    instantiated at the elements the loop reads by its counter, such as
    payees[i]; the solver rejects any instance whose key type does not match.
    """
    out = []
    seen = set()
    for text in texts or []:
        binders, body = _universal(text)
        if not binders or "forall" in body or "exists" in body:
            continue
        names = [name for name, _ in binders]
        pools = [(indices or []) if INTEGER_TYPE.match(kind) else list(elements) for _, kind in binders]
        for choice in itertools.product(*pools):
            if len(set(choice)) < len(choice):
                continue
            mapping = dict(zip(names, choice))
            instance = re.sub(
                r"\b(" + "|".join(map(re.escape, names)) + r")\b",
                lambda m: mapping[m.group(1)],
                body,
            )
            key = _key(instance)
            if key not in seen:
                seen.add(key)
                out.append(instance)
    return out


SHIFTED = re.compile(r"^(?P<base>.*\S)\s*[+-]\s*\d+$")


def _unshifted(term):
    match = SHIFTED.match(_strip(term))
    if not match:
        return None
    base = _strip(match.group("base"))
    if re.fullmatch(r"-?\d+", base):
        return None
    return base


def drop_shifted(candidates):
    """
    Remove relaxations that only move a symbolic bound by a constant.

    Once x <= total is a candidate, x <= total + 1 adds nothing worth checking:
    it is implied by the first and says no more about the loop. A bound moved
    against a plain number, such as sumSoFar <= 105, is kept, since that is
    the relaxation Constraint Relaxation is meant to produce.
    """
    present = set()
    for text in candidates:
        parts = split_comparison(text)
        if parts is not None:
            present.add((_key(parts[0]), _key(parts[2])))
    out = []
    for text in candidates:
        parts = split_comparison(text)
        if parts is not None:
            left, _, right = parts
            right_base = _unshifted(right)
            left_base = _unshifted(left)
            if right_base is not None and (_key(left), _key(right_base)) in present:
                continue
            if left_base is not None and (_key(left_base), _key(right)) in present:
                continue
        out.append(text)
    return out
