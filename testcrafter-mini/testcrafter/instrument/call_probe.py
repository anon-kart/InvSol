from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Tuple

from .loop_probe import Edit, SourceIndex

MARKER = "[INVSOL]"


@dataclass
class CallProbe:
    function: str
    offset: int
    kind: str

    def to_dict(self) -> Dict[str, Any]:
        return {"function": self.function, "offset": self.offset, "kind": self.kind}


def _span(src: Optional[str]) -> Optional[Tuple[int, int]]:
    try:
        start, length = (int(x) for x in str(src).split(":")[:2])
    except (TypeError, ValueError):
        return None
    return start, length


def build_edits(source: str, ir: Dict[str, Any]) -> Tuple[List[Edit], List[CallProbe]]:
    """
    Record whether each low-level call whose result is discarded succeeded.

    The statement x.call(data); becomes console.log(marker, x.call(data));
    the call runs once, as before, and its flag goes straight to the log, so
    no local is added to functions that are already close to the stack limit.
    Since 0.5 a low-level call returns a pair, which needs a local to take it
    apart. The log carries the call's byte offset in the original file, which
    is how the auditor names the same call in succeeded(offset).
    """
    contract = ir.get("contract") or ir
    index = SourceIndex(source)
    edits: List[Edit] = []
    probes: List[CallProbe] = []
    for fn in contract.get("functions") or []:
        if fn.get("synthetic") or (fn.get("mutability") or "") in ("view", "pure"):
            continue
        name = fn.get("name") or ""
        for site in fn.get("unchecked_calls") or []:
            statement = _span(site.get("src"))
            call = _span(site.get("call_src"))
            if statement is None or call is None:
                continue
            start = index.char_offset(statement[0])
            end = index.char_offset(statement[0] + statement[1])
            call_start = index.char_offset(call[0])
            call_end = index.char_offset(call[0] + call[1])
            rest = source[end:]
            stripped = rest.lstrip()
            if not stripped.startswith(";"):
                continue
            end += len(rest) - len(stripped) + 1
            flag = f"__invsol_ok_{call[0]}"
            text = source[call_start:call_end]
            label = f'"{MARKER} CALLOK {name} {call[0]}"'
            if site.get("result") == "bool":
                text = f"console.log({label}, {text});"
            else:
                text = f"{{ (bool {flag}, ) = {text}; console.log({label}, {flag}); }}"
            edits.append(Edit(offset=start, length=end - start, text=text))
            probes.append(CallProbe(function=name, offset=call[0], kind=str(site.get("kind") or "")))
    return edits, probes
