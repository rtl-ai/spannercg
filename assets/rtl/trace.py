# SPDX-License-Identifier: MIT
"""Local RTL queries using slang and slang-netlist."""

import json
import re
import sys
from importlib.metadata import version as package_version
from pathlib import Path

try:
    engines = {name: package_version(name) for name in ("pyslang", "pyslang-netlist")}
    if engines != {"pyslang": "12.2.0", "pyslang-netlist": "0.14.0"}:
        raise ImportError("Unsupported engine pair")
    import pyslang as ps
    import pyslang_netlist as nl
except ImportError:
    print(json.dumps({"error": "Install pyslang and pyslang-netlist using assets/rtl/requirements.txt"}))
    sys.exit(0)


def source(sm, loc):
    loc = sm.getFullyExpandedLoc(loc)
    path = sm.getFullPath(loc.buffer).relative_to(Path.cwd())
    return {"file": path.as_posix(), "line": sm.getLineNumber(loc),
            "column": sm.getColumnNumber(loc)}


def check(sm, diagnostics, context):
    engine = ps.DiagnosticEngine(sm)
    for diag in diagnostics:
        message = engine.formatMessage(diag)
        loc = None
        if diag.location and diag.location != ps.SourceLocation.NoLocation and sm.getFullPath(
                sm.getFullyExpandedLoc(diag.location).buffer).is_absolute():
            loc = source(sm, diag.location)
        if diag.isError():
            if loc:
                message = f"{loc['file']}:{loc['line']}:{loc['column']}: {message}"
            raise ValueError(message)
        context["warningCount"] += 1
        if len(context["warnings"]) < 10:
            context["warnings"].append({"message": message, "source": loc})


def segment(expr):
    """Simple equal-width wiring. Use elaborated indices, never parse HDL text."""
    if isinstance(expr, ps.ast.NamedValueExpression):
        return expr.symbol.hierarchicalPath, 0, expr.type.bitWidth
    if isinstance(expr, (ps.ast.RangeSelectExpression, ps.ast.ElementSelectExpression)):
        if not isinstance(expr.value, ps.ast.NamedValueExpression):
            return None
        if isinstance(expr, ps.ast.RangeSelectExpression):
            if expr.selectionKind.name != "Simple":
                return None
            index = expr.right.constant
        else:
            index = expr.selector.constant
        if index is not None:
            base = expr.value
            return base.symbol.hierarchicalPath, base.type.fixedRange.translateIndex(int(index.value)), expr.type.bitWidth
    return None


def describe(node, signals, lo=None, hi=None):
    result = {"kind": node.kind.name}
    if hasattr(node, "path"):
        result["path"] = node.path
        if node.path in signals:
            bounds = signals[node.path]
            step = 1 if bounds.isDescending else -1
            if lo is None:
                lo, hi = node.bounds.lower, node.bounds.upper
            result["range"] = [bounds.right + step * hi, bounds.right + step * lo]
    if isinstance(node, nl.Constant):
        result["value"] = node.value
    return result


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
    if design.get("standard", "1800-2023") not in ("1364-2005", "1800-2017", "1800-2023"):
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


def run(query):
    design = design_config()
    standard = design.get("standard", "1800-2023")
    version = {"1364-2005": ps.LanguageVersion.v1364_2005,
               "1800-2017": ps.LanguageVersion.v1800_2017,
               "1800-2023": ps.LanguageVersion.v1800_2023}[standard]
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
    if query["mode"] == "list":
        entries = {}

        def visit(symbol):
            if not isinstance(symbol, (ps.ast.PortSymbol, ps.ast.NetSymbol, ps.ast.VariableSymbol)):
                return
            path = symbol.hierarchicalPath
            if not symbol.name or not path.startswith(design["top"] + ".") or query["signal"] not in path:
                return
            if not symbol.type.isIntegral or not symbol.declaringDefinition:
                return
            bounds = symbol.type.fixedRange
            row = {"kind": symbol.kind.name, "path": path, "unit": symbol.declaringDefinition.name,
                   "range": [bounds.left, bounds.right], "source": source(sm, symbol.location)}
            if isinstance(symbol, ps.ast.PortSymbol):
                row["direction"] = {"In": "input", "Out": "output", "InOut": "inout",
                                    "Ref": "ref"}[symbol.direction.name]
                entries[path] = row
            else:
                entries.setdefault(path, row)

        comp.getRoot().visit(visit)
        return {**context, "nodes": sorted(entries.values(), key=lambda n: n["path"])}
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
    signals = {}
    assigns = []
    write_sites = []
    locations = {}
    values = {}
    inputs = {}
    outputs = {}
    unpacked = set()

    def collect(symbol):
        if isinstance(symbol, (ps.ast.PortSymbol, ps.ast.NetSymbol, ps.ast.VariableSymbol)):
            if symbol.type.isUnpackedArray:
                unpacked.add(symbol.hierarchicalPath)
            if symbol.type.isIntegral:
                signals[symbol.hierarchicalPath] = symbol.type.fixedRange
                locations[symbol.hierarchicalPath] = symbol.location
                if isinstance(symbol, (ps.ast.VariableSymbol, ps.ast.NetSymbol)):
                    values[symbol.hierarchicalPath] = symbol
        if isinstance(symbol, ps.ast.InstanceSymbol):
            for connection in symbol.portConnections:
                port = connection.port
                if isinstance(port, ps.ast.PortSymbol) and port.direction.name == "In":
                    inputs[port.hierarchicalPath] = segment(connection.expression)
                elif isinstance(port, ps.ast.PortSymbol) and port.direction.name == "Out" and isinstance(connection.expression, ps.ast.AssignmentExpression):
                    outputs[port.hierarchicalPath] = segment(connection.expression.left)
        if isinstance(symbol, ps.ast.AssignmentExpression):
            write_sites.append(symbol)
        if isinstance(symbol, ps.ast.ContinuousAssignSymbol):
            assigns.append(symbol.assignment)

    comp.getRoot().visit(collect)
    named = {n.path for n in graph if hasattr(n, "path")}
    aliases = {}
    for wire, extent in signals.items():
        if wire not in named:
            for driver in graph.get_drivers(wire, 0, extent.width - 1):
                if isinstance(driver, nl.Assignment):
                    aliases.setdefault(driver.ID, set()).add(wire)

    def node_path(n):
        names = aliases.get(n.ID, set())
        return next(iter(names)) if len(names) == 1 else getattr(n, "path", None)

    def display(node, lo=None, hi=None):
        result = describe(node, signals, lo, hi)
        if node_path(node):
            result["path"] = node_path(node)
        if result.get("path") in locations:
            result["source"] = source(sm, locations[result["path"]])
        if isinstance(node, nl.State):
            result["sensitivity"] = [{"path": node_path(n), "edge": edge.name}
                                     for n, edge in graph.get_sensitivity(node)]
        return result

    def selection(name):
        match = re.fullmatch(r"(.+)\[(-?\d+)(?::(-?\d+))?\]", name)
        path = match[1] if match else name
        if path not in signals and path not in unpacked:
            matches = sorted(p for p in signals.keys() | unpacked if p.endswith("." + path))
            if not matches:
                raise ValueError(f"Unknown signal {name}. Use list to find the full path.")
            if len(matches) > 1:
                raise ValueError(f"Ambiguous signal {name}. Choose from {', '.join(matches[:10])}")
            path = matches[0]
        if path in unpacked:
            raise ValueError(f"Cannot trace unpacked array {path} as a packed signal")
        bounds = signals[path]
        lo, hi = 0, bounds.width - 1
        if match:
            left, right = int(match[2]), int(match[3] or match[2])
            if min(left, right) < bounds.lower or max(left, right) > bounds.upper:
                raise ValueError(f"{name} is outside declared range {bounds}")
            hi, lo = bounds.translateIndex(left), bounds.translateIndex(right)
            if hi < lo:
                raise ValueError(f"{name} reverses the direction of {bounds}")
        return path, lo, hi

    context["precision"] = "conservative"
    path, lo, hi = selection(query["signal"])
    def endpoints(name, first, last):
        matches = graph.lookup_by_range(name, first, last)
        # An output may have its own State node at the same hierarchical path.
        ports = [n for n in matches if isinstance(n, nl.Port)]
        return ports or matches or graph.get_drivers(name, first, last)

    def endpoint_row(node, requested, first, last):
        if getattr(node, "path", requested) != requested:
            bounds = signals[requested]
            step = 1 if bounds.isDescending else -1
            return {"path": requested, "kind": values[requested].kind.name,
                    "source": source(sm, locations[requested]),
                    "range": [bounds.right + step * last, bounds.right + step * first]}
        if hasattr(node, "bounds"):
            return display(node, max(first, node.bounds.lower), min(last, node.bounds.upper))
        return display(node)

    roots = endpoints(path, lo, hi)
    if query["mode"] == "path":
        target, tlo, thi = selection(query["to"])
        wire = inputs.get(target)
        if wire and wire[0] == path and wire[2] == signals[target].width:
            if hi < wire[1] + tlo or lo > wire[1] + thi:
                return {**context, "nodes": [], "status": "no-modeled-path"}
        goals = endpoints(target, tlo, thi)
        # Keep bit identity for full-width direct copies in the native witness.
        copies = set()
        for assignment in write_sites:
            a, b = segment(assignment.left), segment(assignment.right)
            if a and b and a[0] in signals and b[0] in signals:
                if a[2] == b[2] == signals[a[0]].width == signals[b[0]].width:
                    copies.add((b[0], a[0]))
        for name, part in inputs.items():
            if part and part[0] in signals and name in signals and part[2] == signals[name].width == signals[part[0]].width:
                copies.add((part[0], name))
        for name, part in outputs.items():
            if part and part[0] in signals and name in signals and part[2] == signals[name].width == signals[part[0]].width:
                copies.add((name, part[0]))

        def refine(rows):
            previous = None
            first, last = lo, hi
            result = []
            for row in rows:
                name = row.get("path")
                if name not in signals:
                    result.append(row)
                    continue
                if previous:
                    if (bridge := inputs.get(name)) and (previous, bridge[0]) in copies and (bridge[0], name) in copies:
                        wire = bridge[0]
                        result.append({"path": wire, "kind": values[wire].kind.name,
                                       "source": source(sm, locations[wire]), "range": selected_range(wire, first, last)})
                    elif previous != name and (previous, name) not in copies:
                        first, last = 0, signals[name].width - 1
                if "range" in row:
                    left, right = row["range"]
                    bounds = signals[name]
                    first, last = max(first, bounds.translateIndex(right)), min(last, bounds.translateIndex(left))
                    if first > last:
                        return []
                row["range"] = selected_range(name, first, last)
                previous = name
                result.append(row)
            return result

        def selected_range(name, first, last):
            bounds = signals[name]
            step = 1 if bounds.isDescending else -1
            return [bounds.right + step * last, bounds.right + step * first]

        finder = nl.PathFinder()
        find = finder.find if query.get("throughRegisters") else finder.find_comb
        for start in roots:
            for goal in goals:
                witness = find(start, goal)
                if not witness.empty():
                    if len(witness) == 3 and hasattr(goal, "bounds") and isinstance(witness[1], nl.Assignment):
                        spans = []
                        for expr in assigns:
                            lhs, rhs = segment(expr.left), segment(expr.right)
                            if lhs and rhs and lhs[0] == target and rhs[0] == path and lhs[2] == rhs[2]:
                                a = max(tlo, goal.bounds.lower, lhs[1])
                                b = min(thi, goal.bounds.upper, lhs[1] + lhs[2] - 1)
                                if a <= b:
                                    spans.append((a + rhs[1] - lhs[1], b + rhs[1] - lhs[1]))
                        if spans and not any(a <= hi and b >= lo for a, b in spans):
                            continue
                    nodes = [display(n) for n in witness]
                    nodes[0] = endpoint_row(start, path, lo, hi)
                    nodes[-1] = endpoint_row(goal, target, tlo, thi)
                    nodes = refine(nodes)
                    if nodes:
                        return {**context, "nodes": nodes, "status": "ok"}
        return {**context, "nodes": [], "status": "no-modeled-path"}
    if query["mode"] in {"fanin", "fanout"}:
        incoming = query["mode"] == "fanin"
        walk = graph.get_comb_fan_in if incoming else graph.get_comb_fan_out
        cone = {n.ID: n for root in roots for n in walk(root)}
        if incoming:
            boundary = {d.ID: d for n in cone.values() for d in graph.get_drivers(n)
                        if isinstance(d, nl.State)}
        else:
            boundary = {n.ID: n for n in graph if isinstance(n, nl.State)
                        and any(d.ID in cone for d in graph.get_drivers(n))}
        for root in roots:
            cone.pop(root.ID, None)
        wires = []
        for name, wire in inputs.items():
            if wire and name in signals and wire[2] == signals[name].width:
                port = (name, 0, wire[2])
                src, dst = (port, wire) if incoming else (wire, port)
                if src[0] == path:
                    wires.append((src, dst))
        for name, wire in outputs.items():
            if wire and name in signals and wire[2] == signals[name].width:
                port = (name, 0, wire[2])
                src, dst = (wire, port) if incoming else (port, wire)
                if src[0] == path:
                    wires.append((src, dst))
        for expr in assigns:
            left, right = segment(expr.left), segment(expr.right)
            if not left or not right or left[2] != right[2]:
                continue
            src, dst = (left, right) if incoming else (right, left)
            if src[0] == path:
                wires.append((src, dst))
        nodes = []
        for n in (cone | boundary).values():
            if not node_path(n) and not isinstance(n, nl.Constant):
                continue
            found = False
            for src, dst in wires:
                if dst[0] != getattr(n, "path", None):
                    continue
                begin = max(n.bounds.lower, dst[1])
                end = min(n.bounds.upper, dst[1] + dst[2] - 1)
                if begin > end:
                    continue
                found = True
                delta = dst[1] - src[1]
                first, last = max(begin, lo + delta), min(end, hi + delta)
                if first <= last:
                    nodes.append(display(n, first, last))
            if not found:
                nodes.append(display(n))
        return {**context, "nodes": nodes, "precision": "conservative"}
    writes = []
    # Analysis can merge writes from a process and reuse the first instance body.
    for expr in write_sites:
        part = segment(expr.left)
        if part and part[0] == path and part[1] <= hi and part[1] + part[2] > lo:
            loc = source(sm, expr.left.sourceRange.start)
            if loc not in writes:
                writes.append(loc)
    if path in values:
        for driver in analysis.getDrivers(values[path]):
            first, last = driver.bounds
            if not driver.isInputPort and first <= hi and last >= lo:
                loc = source(sm, driver.sourceRange.start)
                if loc not in writes:
                    writes.append(loc)
    context["writes"] = sorted(writes, key=lambda s: (s["file"], s["line"], s["column"]))
    nodes = []
    for port in roots:
        if getattr(port, "path", path) != path:
            nodes.append(display(port))
            continue
        sensitivity = {n.ID for n, _ in graph.get_sensitivity(port)} if isinstance(port, nl.State) else set()
        for driver in graph.get_drivers(port):
            if driver.ID in sensitivity:
                continue
            wire = outputs.get(getattr(driver, "path", None))
            if isinstance(driver, nl.State) and driver.path == path:
                nodes.append(display(driver, max(lo, driver.bounds.lower), min(hi, driver.bounds.upper)))
            elif wire and wire[0] == path and wire[2] == signals[driver.path].width:
                begin = max(driver.bounds.lower, lo - wire[1])
                end = min(driver.bounds.upper, hi - wire[1])
                if begin <= end:
                    nodes.append(display(driver, begin, end))
            elif isinstance(driver, nl.Assignment) and not node_path(driver):
                for src in graph.get_drivers(driver):
                    if node_path(src) and not hasattr(src, "path"):
                        nodes.append(display(src))
                        continue
                    count = len(nodes)
                    for expr in assigns:
                        left = segment(expr.left)
                        right = segment(expr.right)
                        if not left or not right or left[0] != path or right[0] != getattr(src, "path", None):
                            continue
                        if left[2] != right[2]:
                            continue
                        start = max(lo, left[1], port.bounds.lower)
                        stop = min(hi, left[1] + left[2] - 1, port.bounds.upper)
                        if start <= stop:
                            delta = right[1] - left[1]
                            nodes.append(display(src, start + delta, stop + delta))
                    if len(nodes) == count:
                        nodes.append(display(src))
            elif (wire := inputs.get(path)) and wire[0] == getattr(driver, "path", None) and wire[2] == signals[path].width:
                nodes.append(display(driver, wire[1] + max(lo, port.bounds.lower),
                                     wire[1] + min(hi, port.bounds.upper)))
            else:
                nodes.append(display(driver))
    return {**context, "nodes": nodes, "status": "ok" if nodes else "no-modeled-driver", "precision": "conservative"}


if __name__ == "__main__":
    try:
        request = json.loads(sys.argv[1])
        result = run(request)
        rows = result["nodes"]
        offset = request.get("offset", 0)
        end = offset + request.get("limit", 200) if request["mode"] != "path" else len(rows)
        result.update(total=len(rows), offset=offset, truncated=end < len(rows), nodes=rows[offset:end])
        print(json.dumps(result))
    except ValueError as error:
        print(json.dumps({"error": str(error)}))
