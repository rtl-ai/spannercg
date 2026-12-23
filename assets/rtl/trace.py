# SPDX-License-Identifier: MIT
"""Local RTL queries using slang and slang-netlist."""

from collections import defaultdict, deque
from dataclasses import dataclass
import json
import re
import sys
from importlib.metadata import version as package_version
from pathlib import Path

try:
    # These bindings share native objects. Check the packaged pins before importing.
    pins = Path(__file__).with_name("requirements.txt").read_text(encoding="utf-8")
    required = dict(line.split("==") for line in pins.splitlines() if "==" in line and not line.startswith("#"))
    engines = {name: package_version(name) for name in ("pyslang", "pyslang-netlist")}
    if any(required[name] != version for name, version in engines.items()):
        raise ImportError("Unsupported engine pair")
    import pyslang as ps
    import pyslang_netlist as nl
except (ImportError, OSError, KeyError):
    print(json.dumps({"error": "Install pyslang and pyslang-netlist using assets/rtl/requirements.txt"}))
    sys.exit(0)


def source(sm, loc):
    if not loc or loc == ps.SourceLocation.NoLocation:
        return None
    loc = sm.getFullyExpandedLoc(loc)
    path = sm.getFullPath(loc.buffer)
    if not path.is_absolute():
        return None
    path = local(path).relative_to(Path.cwd())
    return {"file": path.as_posix(), "line": sm.getLineNumber(loc),
            "column": sm.getColumnNumber(loc)}


def check(sm, diagnostics, context):
    engine = ps.DiagnosticEngine(sm)
    for diag in diagnostics:
        message = engine.formatMessage(diag)
        loc = source(sm, diag.location)
        if diag.isError():
            if loc:
                message = f"{loc['file']}:{loc['line']}:{loc['column']}: {message}"
            raise ValueError(message)
        context["warningCount"] += 1
        if len(context["warnings"]) < 10:
            context["warnings"].append({"message": message, "source": loc})


STANDARDS = {
    "1364-2005": ps.LanguageVersion.v1364_2005,
    "1800-2017": ps.LanguageVersion.v1800_2017,
    "1800-2023": ps.LanguageVersion.v1800_2023,
}


def local(path):
    resolved = path.resolve()
    if not resolved.is_relative_to(Path.cwd()):
        raise ValueError("RTL paths outside the project are not allowed")
    return resolved


def design_config():
    config = local(Path("spannercg.rtl.json"))
    if not config.is_file():
        raise ValueError("Missing spannercg.rtl.json. Set top and files in the project root.")
    try:
        design = json.loads(config.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid spannercg.rtl.json at line {exc.lineno}, column {exc.colno}") from exc
    if not isinstance(design, dict):
        raise ValueError("Expected a design object in spannercg.rtl.json")
    known = {"top", "files", "standard", "defines", "parameters", "includeDirs"}
    for key in design.keys() - known:
        raise ValueError(f"Unknown RTL setting {key}")
    identifier = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")
    if not isinstance(design.get("top"), str) or not identifier.fullmatch(design["top"]):
        raise ValueError("top must be a module identifier")
    if not isinstance(design.get("standard", ""), str) or design.get("standard", "1800-2023") not in STANDARDS:
        raise ValueError("Unsupported language standard")
    for option in ("defines", "parameters"):
        mapping = design.get(option, {})
        if not isinstance(mapping, dict):
            raise ValueError(f"{option} must be an object")
        for key, value in mapping.items():
            if not identifier.fullmatch(key) or type(value) not in (str, int):
                raise ValueError(f"{option}.{key} requires an identifier and integer or string value")
    if not design.get("files"):
        raise ValueError("files must be non-empty")
    for key, exists in (("files", Path.is_file), ("includeDirs", Path.is_dir)):
        paths = design.get(key, [])
        if not isinstance(paths, list) or any(not isinstance(p, str) or not p for p in paths):
            raise ValueError(f"{key} must be an array of non-empty paths")
        seen = set()
        for name in paths:
            path = local(Path(name))
            if not exists(path):
                raise ValueError(f"Missing {key} entry {name}")
            if path in seen:
                raise ValueError(f"Duplicate {key} entry {name}")
            seen.add(path)
    return design


def elaborate():
    design = design_config()
    standard = design.get("standard", "1800-2023")
    version = STANDARDS[standard]
    context = {"top": design["top"], "standard": standard, "engines": engines,
               "warnings": [], "warningCount": 0}
    sm = ps.SourceManager()
    options = ps.ast.CompilationOptions()
    options.languageVersion = version
    options.topModules = {design["top"]}
    options.paramOverrides = [f"{k}={v}" for k, v in design.get("parameters", {}).items()]
    comp = ps.ast.Compilation(ps.Bag([options]))
    pre = ps.parsing.PreprocessorOptions()
    pre.additionalIncludePaths = design.get("includeDirs", [])
    pre.predefines = [f"{k}={v}" for k, v in design.get("defines", {}).items()]
    parsing = [ps.parsing.LexerOptions(), pre, ps.parsing.ParserOptions()]
    for option in parsing:
        option.languageVersion = version
    for file in design["files"]:
        comp.addSyntaxTree(ps.syntax.SyntaxTree.fromFile(file, sm, ps.Bag(parsing)))
    # Reject external includes before reporting diagnostics or exposing any result.
    # The native preprocessor has already opened headers. Only analyze trusted RTL.
    for buffer in sm.getAllBuffers():
        path = sm.getFullPath(buffer)
        if path.is_absolute():
            local(path)
    check(sm, comp.getAllDiagnostics(), context)
    top = comp.getRoot().topInstances[0]
    parameters = {p.name for p in top.body.parameters if not p.isLocalParam}
    for key in design.get("parameters", {}):
        if key not in parameters:
            raise ValueError(f"Unknown top parameter {key}")
    return sm, comp, context


def build_netlist(comp, sm, context):
    # Force lazy semantic analysis before freezing the compilation for slang's analyses.
    nl.VisitAll().run(comp)
    comp.freeze()
    analysis = ps.analysis.AnalysisManager()
    try:
        analysis.analyze(comp)
    finally:
        comp.unfreeze()
    check(sm, analysis.getDiagnostics(), context)
    graph = nl.NetlistGraph()
    graph.build(comp, analysis, parallel=False)
    return analysis, graph


@dataclass(frozen=True, slots=True)
class Span:
    """Inclusive offsets, with zero at the rightmost bit of the declared vector."""
    name: str
    lo: int
    hi: int

    @property
    def width(self):
        return self.hi - self.lo + 1

    def clip(self, lo, hi):
        lo, hi = max(self.lo, lo), min(self.hi, hi)
        return Span(self.name, lo, hi) if lo <= hi else None

    def declared(self, bounds):
        step = 1 if bounds.isDescending else -1
        return [bounds.right + step * self.hi, bounds.right + step * self.lo]


def segment(expr):
    """Use slang's elaborated constants. Dynamic or compound expressions stay conservative."""
    if isinstance(expr, ps.ast.NamedValueExpression):
        if expr.type.isIntegral and expr.type.fixedRange.width == expr.type.bitWidth:
            return Span(expr.symbol.hierarchicalPath, 0, expr.type.bitWidth - 1)
        return None
    if isinstance(expr, ps.ast.RangeSelectExpression) and expr.selectionKind.name == "Simple":
        index = expr.right.constant
    elif isinstance(expr, ps.ast.ElementSelectExpression):
        index = expr.selector.constant
    else:
        return None
    base = expr.value
    if index is None or not isinstance(base, ps.ast.NamedValueExpression) or not segment(base):
        return None
    if index.value.hasUnknown:
        return None
    offset = base.type.fixedRange.translateIndex(int(index.value))
    return Span(base.symbol.hierarchicalPath, offset, offset + expr.type.bitWidth - 1)


class Wiring:
    """Refine a native dependency only where slang proves a static one-to-one bit mapping."""

    def __init__(self):
        self.links = defaultdict(set)
        self.inputs = defaultdict(set)

    def add(self, src, dst):
        if src and dst and src.width == dst.width:
            self.links[src.name, dst.name].add((src, dst))

    def port(self, connection):
        port = connection.port
        if not isinstance(port, ps.ast.PortSymbol) or port.direction.name not in ("In", "Out"):
            return
        arg = connection.expression
        incoming = port.direction.name == "In"
        if not incoming and isinstance(arg, ps.ast.AssignmentExpression):
            arg = arg.left
        if not arg or not port.type.isIntegral or arg.type.bitWidth != port.type.bitWidth:
            return
        # In {data, enable, error}, error occupies the least significant bit.
        parts = reversed(arg.operands) if isinstance(arg, ps.ast.ConcatenationExpression) else (arg,)
        offset = 0
        for part in parts:
            width = part.type.bitWidth
            external = segment(part)
            pin = Span(port.hierarchicalPath, offset, offset + width - 1)
            if external and incoming:
                self.add(external, pin)
                self.inputs[pin.name].add(external.name)
            elif external:
                self.add(pin, external)
            offset += width

    def bridge(self, src, dst):
        # An intermediate net can be folded into its driving instance's output.
        wires = [wire for wire in self.inputs.get(dst, ()) if (src, wire) in self.links]
        return wires[0] if len(wires) == 1 else None

    def project(self, start, end, reverse=False):
        """Intersect a loaded/driven range with each static wire at this hop."""
        if start.name == end.name:
            return [part] if (part := end.clip(start.lo, start.hi)) else []
        key = (end.name, start.name) if reverse else (start.name, end.name)
        if key not in self.links:
            return [end]  # Complex expressions use the native graph's full range.
        parts = set()
        for src, dst in self.links[key]:
            if reverse:
                src, dst = dst, src
            overlap = start.clip(src.lo, src.hi)
            if overlap:
                delta = dst.lo - src.lo
                part = end.clip(overlap.lo + delta, overlap.hi + delta)
                if part:
                    parts.add(part)
        return sorted(parts, key=lambda part: part.lo)


class Design:
    """Index elaborated symbol paths once, preferring a port over its backing variable."""

    def __init__(self, comp, sm, top, tracing):
        self.sm = sm
        self.signals = {}
        self.values = {}
        self.unsupported = {}
        self.wiring = Wiring()
        self.sites = defaultdict(list)
        self.by_position = defaultdict(set)

        def collect(item):
            if isinstance(item, (ps.ast.PortSymbol, ps.ast.VariableSymbol, ps.ast.NetSymbol)):
                if item.name and item.declaringDefinition and item.hierarchicalPath.startswith(top + "."):
                    self.record(item)
            elif tracing and isinstance(item, ps.ast.InstanceSymbol):
                for connection in item.portConnections:
                    self.wiring.port(connection)
            elif tracing and isinstance(item, ps.ast.AssignmentExpression):
                left = segment(item.left)
                if left:
                    self.site(left, item.left.sourceRange.start)
                    self.wiring.add(segment(item.right), left)

        comp.getRoot().visit(collect)

    def record(self, symbol):
        path = symbol.hierarchicalPath
        if symbol.type.isUnpackedArray:
            self.unsupported[path] = "unpacked array"
        elif symbol.type.isIntegral:
            if symbol.type.fixedRange.width != symbol.type.bitWidth:
                self.unsupported[path] = "multidimensional packed array"
            elif isinstance(symbol, ps.ast.PortSymbol):
                self.signals[path] = symbol
            else:
                self.signals.setdefault(path, symbol)
                self.values[path] = symbol
                if isinstance(symbol, ps.ast.NetSymbol) and symbol.initializer:
                    whole = self.full(path)
                    self.site(whole, symbol.initializer.sourceRange.start)
                    self.wiring.add(segment(symbol.initializer), whole)

    def site(self, part, loc):
        self.sites[part.name].append((part, loc))
        loc = self.sm.getFullyExpandedLoc(loc)
        self.by_position[self.sm.getLineNumber(loc), self.sm.getColumnNumber(loc)].add(part.name)

    def writes(self, selection, analysis):
        # Analysis may merge multiple writes in one always block or reuse an instance body.
        sites = list(self.sites[selection.name])
        if selection.name in self.values:
            for driver in analysis.getDrivers(self.values[selection.name]):
                if not driver.isInputPort:
                    sites.append((Span(selection.name, *driver.bounds), driver.sourceRange.start))
        locations = {}
        for part, loc in sites:
            if selection.clip(part.lo, part.hi) and (position := source(self.sm, loc)):
                locations[position["file"], position["line"], position["column"]] = position
        return [locations[key] for key in sorted(locations)]

    def full(self, name):
        return Span(name, 0, self.signals[name].type.bitWidth - 1)

    def select(self, name):
        match = re.fullmatch(r"(.+)\[(-?\d+)(?::(-?\d+))?\]", name)
        path = match[1] if match else name
        if path not in self.signals and path not in self.unsupported:
            names = self.signals.keys() | self.unsupported.keys()
            matches = sorted(p for p in names if p.endswith("." + path))
            if not matches:
                raise ValueError(f"Unknown signal {name}. Use list to find the full path.")
            if len(matches) > 1:
                raise ValueError(f"Ambiguous signal {name}. Choose from {', '.join(matches[:10])}")
            path = matches[0]
        if path in self.unsupported:
            raise ValueError(f"Cannot trace {self.unsupported[path]} {path} as a packed signal")
        if not match:
            return self.full(path)
        bounds = self.signals[path].type.fixedRange
        left, right = int(match[2]), int(match[3] or match[2])
        if min(left, right) < bounds.lower or max(left, right) > bounds.upper:
            raise ValueError(f"{name} is outside declared range {bounds}")
        hi, lo = bounds.translateIndex(left), bounds.translateIndex(right)
        if hi < lo:
            raise ValueError(f"{name} reverses the direction of {bounds}")
        return Span(path, lo, hi)

    def describe(self, part):
        symbol = self.signals[part.name]
        row = {"path": part.name, "kind": symbol.kind.name,
               "range": part.declared(symbol.type.fixedRange)}
        if loc := source(self.sm, symbol.location):
            row["source"] = loc
        return row

    def listing(self, fragment):
        rows = []
        for name, symbol in sorted(self.signals.items()):
            if fragment not in name:
                continue
            row = self.describe(self.full(name))
            row["unit"] = symbol.declaringDefinition.name
            if isinstance(symbol, ps.ast.PortSymbol):
                row["direction"] = {"In": "input", "Out": "output", "InOut": "inout",
                                    "Ref": "ref"}[symbol.direction.name]
            rows.append(row)
        return rows


class Trace:
    """Ask slang-netlist for reachability. Apply declared bit ranges to its results."""

    def __init__(self, design, graph):
        self.design = design
        self.graph = graph
        self.wiring = design.wiring
        self.aliases = {}
        self.folded = {}

    def folded_drivers(self, part):
        if part not in self.folded:
            self.folded[part] = self.graph.get_drivers(part.name, part.lo, part.hi)
        return self.folded[part]

    def name(self, node):
        if not isinstance(node, nl.Assignment):
            return getattr(node, "path", None)
        if node.ID not in self.aliases:
            # The native file table is separate from slang's SourceManager. Position
            # only narrows candidates. Confirm identity with the graph's node IDs.
            loc = node.get_location()
            possible = self.design.by_position.get(loc[1:], ()) if loc else ()
            matches = []
            for name in possible:
                if name not in self.design.signals:
                    continue
                whole = self.design.full(name)
                if self.graph.lookup_by_range(name, whole.lo, whole.hi):
                    continue
                if any(n.ID == node.ID for n in self.folded_drivers(whole)):
                    matches.append(name)
            self.aliases[node.ID] = matches[0] if len(matches) == 1 else None
        return self.aliases[node.ID]

    def endpoints(self, part):
        matches = self.graph.lookup_by_range(part.name, part.lo, part.hi)
        # Output ports may share a hierarchical path with the state driving them.
        ports = [node for node in matches if isinstance(node, nl.Port)]
        return ports or matches or self.folded_drivers(part)

    def span(self, node, requested=None):
        name = self.name(node)
        if requested and requested.name != name:
            return requested
        if name not in self.design.signals:
            return None
        part = requested or self.design.full(name)
        if hasattr(node, "bounds"):
            return part.clip(node.bounds.lower, node.bounds.upper)
        return part

    def display(self, node, part=None):
        part = part or self.span(node)
        row = self.design.describe(part) if part else {}
        if node is not None and (not part or part.name == self.name(node)):
            row["kind"] = node.kind.name
            if not part and self.name(node):
                row["path"] = self.name(node)
            if isinstance(node, nl.Constant):
                row["value"] = node.value
            if isinstance(node, nl.State):
                row["sensitivity"] = [{"path": self.name(n), "edge": edge.name}
                                      for n, edge in self.graph.get_sensitivity(node)]
        return row

    def route(self, witness, start, goal):
        # Intersect each successive hop, then narrow backwards from the requested
        # sink. Unnamed operators stay in the witness without being given a net.
        steps = []
        previous = None
        for index, node in enumerate(witness):
            requested = start if index == 0 else goal if index == len(witness) - 1 else None
            part = self.span(node, requested)
            if part and previous:
                bridge = self.wiring.bridge(previous, part.name)
                if bridge and bridge in self.design.signals:
                    steps.append((None, self.design.full(bridge)))
            if part:
                previous = part.name
            steps.append((node, part))

        reachable = {}
        active = None
        for index, (_, part) in enumerate(steps):
            if not part:
                continue
            choices = [part] if not active else [
                hit for prior in active for hit in self.wiring.project(prior, part)]
            if not choices:
                return []
            active = list(dict.fromkeys(choices))
            reachable[index] = active

        following = None
        for index, choices in reversed(reachable.items()):
            selected = choices[0] if not following else next(
                hit for choice in choices for hit in self.wiring.project(following, choice, reverse=True))
            steps[index] = (steps[index][0], selected)
            following = selected
        return [self.display(node, part) for node, part in steps]

    def path(self, start, goal, through_registers):
        finder = nl.PathFinder()
        find = finder.find if through_registers else finder.find_comb
        targets = self.endpoints(goal)
        for src in self.endpoints(start):
            for dst in targets:
                if src.ID == dst.ID:
                    # A wire may be represented by the same native node as its
                    # driving port. Only an explicit directed connection qualifies.
                    if (start.name, goal.name) not in self.wiring.links or self.name(src) != start.name:
                        continue
                    witness = [src, dst]
                else:
                    witness = find(src, dst)
                    if witness.empty():
                        continue
                if rows := self.route(witness, start, goal):
                    return rows
        return []

    def project(self, part, node, incoming):
        """Return the selected ranges on the next native node, including folded wires."""
        other = self.span(node)
        if not other:
            yield part, None
            return
        names = (other.name, part.name) if incoming else (part.name, other.name)
        bridge = self.wiring.bridge(*names)
        starts = [part]
        if bridge in self.design.signals:
            starts = self.wiring.project(part, self.design.full(bridge), incoming)
        for start in starts:
            for hit in self.wiring.project(start, other, incoming):
                yield hit, start if bridge in self.design.signals else None

    def drivers(self, selection):
        rows = {}
        for root in self.endpoints(selection):
            part = self.span(root, selection)
            if self.name(root) and self.name(root) != selection.name:
                sources = [root]
            else:
                events = {n.ID for n, _ in self.graph.get_sensitivity(root)} if isinstance(root, nl.State) else set()
                sources = []
                for driver in self.graph.get_drivers(root):
                    if driver.ID in events:
                        continue
                    if isinstance(driver, nl.Assignment) and not self.name(driver):
                        sources.extend(self.graph.get_drivers(driver))
                    else:
                        sources.append(driver)
            for node in sources:
                for projected, via in self.project(part, node, incoming=True):
                    if via:
                        rows[None, via] = self.design.describe(via)
                        continue
                    # One source may feed several assignments. Keep distinct State IDs.
                    key = node.ID, projected
                    rows[key] = self.display(node, projected if self.span(node) else None)
        return list(rows.values())

    def adjacency(self, roots, incoming):
        """Keep slang-netlist's combinational cone plus its first register boundary."""
        walk = self.graph.get_comb_fan_in if incoming else self.graph.get_comb_fan_out
        cone = {n.ID: n for root in roots for n in walk(root)}
        edges = defaultdict(list)
        if incoming:
            for node in cone.values():
                edges[node.ID] = [d for d in self.graph.get_drivers(node)
                                  if d.ID in cone or isinstance(d, nl.State)]
        else:
            # There is no immediate-load accessor in the Python binding.
            for node in self.graph:
                if node.ID in cone or isinstance(node, nl.State):
                    for driver in self.graph.get_drivers(node):
                        if driver.ID in cone:
                            edges[driver.ID].append(node)
        return edges

    def cone(self, selection, incoming):
        roots = self.endpoints(selection)
        edges = self.adjacency(roots, incoming)
        starts = {n.ID for n in roots}
        queue = deque((n, self.span(n, selection)) for n in roots)
        seen, rows = set(), {}
        while queue:
            node, part = queue.popleft()
            key = node.ID, part
            if key in seen:
                continue
            seen.add(key)
            if node.ID not in starts:
                if self.name(node) or isinstance(node, nl.Constant):
                    rows[key] = self.display(node, part if self.span(node) else None)
                if isinstance(node, nl.State):
                    continue
            for neighbor in edges.get(node.ID, ()):
                for projected, via in self.project(part, neighbor, incoming):
                    if via:
                        rows[None, via] = self.design.describe(via)
                    queue.append((neighbor, projected))
        return list(rows.values())


def run(query):
    sm, comp, result = elaborate()
    mode = query["mode"]
    if mode == "list":
        design = Design(comp, sm, result["top"], tracing=False)
        rows = design.listing(query["signal"])
    else:
        analysis, graph = build_netlist(comp, sm, result)
        design = Design(comp, sm, result["top"], tracing=True)
        trace = Trace(design, graph)
        signal = design.select(query["signal"])
        result["precision"] = "conservative"
        if mode == "drivers":
            rows = trace.drivers(signal)
            result["writes"] = design.writes(signal, analysis)
            result["status"] = "ok" if rows else "no-modeled-driver"
        elif mode == "path":
            rows = trace.path(signal, design.select(query["to"]), query.get("throughRegisters", False))
            result["status"] = "ok" if rows else "no-modeled-path"
        else:
            rows = trace.cone(signal, incoming=mode == "fanin")
    offset = query.get("offset", 0)
    end = offset + query.get("limit", 200) if mode != "path" else len(rows)
    return {**result, "total": len(rows), "offset": offset, "truncated": end < len(rows), "nodes": rows[offset:end]}


if __name__ == "__main__":
    try:
        print(json.dumps(run(json.loads(sys.argv[1]))))
    except ValueError as error:
        print(json.dumps({"error": str(error)}))
