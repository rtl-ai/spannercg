# Local RTL signal tracing

Use `spannercg rtl` on this fork to inspect a particular Verilog or SystemVerilog build.
The normal index records source-level `instantiates` edges. This command elaborates
the chosen top and follows dependencies in a fresh local process. It uses no database,
daemon or remote service. It does not change the shared graph or provide an MCP tool.

## Try the included design

From the root of this checkout, use a supported Node version and a Python 3.11+
interpreter with compatible binary wheels. The tested environment uses Python 3.12.
Keep the Python environment outside the RTL project.

```sh
npm ci --ignore-scripts
npm run build
python3 -m venv ../spannercg-rtl-env
export SPANNERCG_RTL_PYTHON="$(cd ../spannercg-rtl-env && pwd)/bin/python"
"$SPANNERCG_RTL_PYTHON" -m pip install --only-binary=:all: -r assets/rtl/requirements.txt

cli=./dist/bin/codegraph.js
design=__tests__/fixtures/verilog
node "$cli" rtl list oddr_inst.d1 -p "$design"
node "$cli" rtl drivers 'data_oddr_inst.d1[6]' -p "$design"
node "$cli" rtl fanin output_q -p "$design"
node "$cli" rtl fanout 'input_d2[2]' -p "$design"
node "$cli" rtl path input_d2 --to output_q -p "$design"
node "$cli" rtl path 'input_d2[2]' --to 'output_q[2]' --through-registers -p "$design" --json
```

The two DDR instances have a port named `d1`. The clock instance receives a
constant 1. Bit 6 on the data instance comes from `ssio_ddr_out.input_d1[6]`.
The last two queries illustrate the register boundary. No combinational path
connects the second input to the output. Allowing state traversal shows
`d_reg_2` sampled on the rising clock edge and `q_reg` on the falling edge.

For an extracted platform bundle, use its `bin/spannercg` launcher and
`lib/assets/rtl/requirements.txt`. Set `SPANNERCG_RTL_PYTHON` to an absolute
interpreter path in each shell. The ordinary index works without Python.

## Configure a design

Create `spannercg.rtl.json` under the directory passed to `-p` (default current
directory). Only `top` and `files` are required. The included example uses this file.

```json
{
  "top": "ssio_ddr_out",
  "standard": "1364-2005",
  "files": ["oddr.v", "ssio_ddr_out.v"],
  "parameters": { "WIDTH": 8 }
}
```

- `top` selects one module. List source files in build order, one compilation
  unit per file. Give explicit paths. Globs, vendor file lists and shell syntax
  are unsupported. Supply the RTL for instantiated modules.
- `standard` is `1364-2005`, `1800-2017` or `1800-2023` (default).
- `includeDirs` is an array of header directories. `defines` is an object
  mapping macro names to integers or strings. Predefines apply to every file.
- `parameters` overrides top-level parameters. Use integers or HDL expressions as
  strings. A string parameter needs HDL quotes, e.g. `{ "TARGET": "\"GENERIC\"" }`.
  Inspect the resulting hierarchy with `list` after changing the build.

**Analyze only trusted local RTL.** Paths must stay within the project, including
symlink targets. The native preprocessor can open headers before their resolved
paths are checked. The process has the current user's file access. Python isolated
mode and a timeout do not sandbox input files.

## Read a trace

| Command | Result |
| --- | --- |
| `list [fragment]` | Matching elaborated integral declarations, with unit, path, source and declared range. Ports also show direction. |
| `drivers SIGNAL` | Immediate modeled sources and available write locations. A state element can drive a port with the same name. Query the register to see its data sources when it has a distinct name. |
| `fanin SIGNAL` | Upstream combinational dependencies up to the first state elements. |
| `fanout SIGNAL` | Loads and downstream combinational dependencies up to the first state elements. |
| `path SIGNAL --to TARGET` | One modeled witness. Add `--through-registers` to permit state traversal. |

Use an exact hierarchical name or an unambiguous suffix. Quote names containing
brackets in the shell. A trailing `[6]` or `[7:4]` selects packed bits in declaration
order. Internal generate indices are part of the instance path. If a name matches
multiple instances, the error lists up to ten choices.

`--json` emits one result. It includes the top, standard, engine versions, warning
count, first ten warnings and nodes. `source` refers to a declaration. `writes`
lists available assignment sites. `sensitivity` shows modeled edge controls.
Only `path` orders nodes as a route. Other commands return up to 200 rows by
default. Use `--limit` (1–1000) and `--offset` to page through `total` rows.
A complete path is never paged. Invalid settings, compiler errors, and worker
failures give a nonzero exit. A valid query can return `no-modeled-driver` or
`no-modeled-path`. Neither proves physical disconnection.

## Precision and limits

- [slang](https://github.com/MikePopoloski/slang/tree/v12.2) (MIT, via
  `pyslang`) parses and elaborates this configuration.
  [slang-netlist](https://github.com/jameshanlon/slang-netlist/tree/v0.14.0)
  (MIT, via `pyslang-netlist`) provides the graph, register sensitivity,
  combinational cones and path search. The native extensions exchange objects.
  Upgrade their pinned versions together.
- Static equal-width copies, simple constant slices and direct concatenated
  port connections can narrow a bus. Dependencies remain conservative.
  Expressions, control inputs, dynamic indices, alias folding, incomplete
  primitives and alternative assignments can widen or hide a dependency.
  A mux may include both data inputs. A register-crossing path can include
  clock or reset influence. A witness need not be unique, shortest or sensitizable.
- Direct queries support one packed dimension. Individual memory words and
  multidimensional arrays are unsupported. The command does not simulate values,
  predict cycle latency, prove timing or CDC safety, or produce a synthesized netlist.
  Check compiler warnings and confirm critical conclusions with the design's own tools.
- Each query recompiles the selected files. The worker has a 60-second timeout
  and a 4 MiB output limit. Start with a smaller top if a design exceeds these limits.

## Verification

Run `npm run build` and `npm test -- __tests__/rtl-trace.test.ts` after setting
`SPANNERCG_RTL_PYTHON`. Set `SPANNERCG_RTL_BUNDLE` to the absolute path of an
unpacked Unix bundle's launcher to include its integration test. Without Python,
only packaging, interpreter and argument checks run. Public RTL sources and
licenses are listed in the [fixture notes](../../__tests__/fixtures/verilog/README.md).
