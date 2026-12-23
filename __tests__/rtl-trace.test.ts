// SPDX-License-Identifier: MIT

import { spawnSync } from 'node:child_process';
import { copyFileSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { traceRtl } from '../src/rtl';

const fixtures = join(__dirname, 'fixtures/verilog');
const ddr = { top: 'ssio_ddr_out', files: ['ssio_ddr_out.v', 'oddr.v'] };

// Optional native dependencies. An explicit environment must work, never skip on import failure.
const withEngines = it.runIf(process.env.SPANNERCG_RTL_PYTHON);
describe('RTL connectivity on public designs', () => {
  let root: string;
  function configure(config: object) {
    writeFileSync(join(root, 'spannercg.rtl.json'), JSON.stringify(config));
  }

  beforeEach(() => {
    root = mkdtempSync(join(tmpdir(), 'rtl-trace-'));
    for (const file of ddr.files) copyFileSync(join(fixtures, file), join(root, file));
    configure(ddr);
  });

  afterEach(() => rmSync(root, { recursive: true, force: true }));

  withEngines('distinguishes the constant and data wired to d1 on two instances of oddr', async () => {
    const data = await traceRtl(root, { mode: 'drivers', signal: 'ssio_ddr_out.data_oddr_inst.d1' });
    const clock = await traceRtl(root, { mode: 'drivers', signal: 'ssio_ddr_out.clk_oddr_inst.d1' });
    expect(data.nodes).toMatchObject([{ kind: 'Port', path: 'ssio_ddr_out.input_d1' }]);
    expect(clock.nodes).toMatchObject([{ kind: 'Constant', value: "1'b1" }]);
  });

  withEngines('applies top parameter overrides only to the ports wired to WIDTH', async () => {
    configure({ ...ddr, parameters: { WIDTH: 8 } });
    const { nodes } = await traceRtl(root, { mode: 'list', signal: 'oddr_inst.d1' });
    expect(nodes).toMatchObject([
      { path: 'ssio_ddr_out.clk_oddr_inst.d1', kind: 'Port', direction: 'input',
        range: [0, 0], source: { file: 'oddr.v', line: 48 } },
      { path: 'ssio_ddr_out.data_oddr_inst.d1', kind: 'Port', direction: 'input',
        range: [7, 0], source: { file: 'oddr.v', line: 48 } },
    ]);
  });

  withEngines('rejects partial elaboration with a source diagnostic for a missing instance definition', async () => {
    configure({ ...ddr, files: ['ssio_ddr_out.v'] });
    await expect(traceRtl(root, { mode: 'list', signal: '' }))
      .rejects.toThrow(/ssio_ddr_out\.v:60:1.*unknown module 'oddr'/i);
  });

  function useFcs() {
    const files = ['axis_eth_fcs.v', 'lfsr.v'];
    for (const file of files) copyFileSync(join(fixtures, file), join(root, file));
    configure({ top: 'axis_eth_fcs', files, parameters: { DATA_WIDTH: 16 } });
  }

  function useXgmii() {
    const file = 'xgmii_interleave.v';
    copyFileSync(join(fixtures, file), join(root, file));
    configure({ top: 'xgmii_interleave', files: [file] });
  }

  withEngines('follows data and control slices to different sources at the XGMII byte boundary', async () => {
    useXgmii();
    const drivers = (bits: string) => traceRtl(root, {
      mode: 'drivers', signal: 'xgmii_interleave.output_xgmii_dc' + bits,
    });
    expect((await drivers('[8]')).nodes).toMatchObject([
      { path: 'xgmii_interleave.input_xgmii_c', range: [0, 0] },
    ]);
    expect((await drivers('[7:5]')).nodes).toMatchObject([
      { path: 'xgmii_interleave.input_xgmii_d', range: [7, 5] },
    ]);
    expect((await drivers('[10:7]')).nodes).toEqual(expect.arrayContaining([
      expect.objectContaining({ path: 'xgmii_interleave.input_xgmii_c', range: [0, 0] }),
      expect.objectContaining({ path: 'xgmii_interleave.input_xgmii_d', range: [7, 7] }),
      expect.objectContaining({ path: 'xgmii_interleave.input_xgmii_d', range: [9, 8] }),
    ]));
  });

  withEngines('distinguishes a declared bit with no modeled driver from an invalid selection', async () => {
    useXgmii();
    const drivers = (bits: string) => traceRtl(root, {
      mode: 'drivers', signal: 'xgmii_interleave.output_xgmii_dc' + bits,
    });
    expect(await drivers('[72]')).toMatchObject({ nodes: [], status: 'no-modeled-driver' });
    await expect(drivers('[73]')).rejects.toThrow(/outside.*72:0/);
    await expect(drivers('[6:10]')).rejects.toThrow(/direction.*72:0/);
  });

  withEngines('returns both active edges driving the same DDR register without tracing through it', async () => {
    const { nodes } = await traceRtl(root, { mode: 'drivers', signal: 'ssio_ddr_out.data_oddr_inst.q' });
    const state = { kind: 'State', path: 'ssio_ddr_out.data_oddr_inst.genblk1.q_reg',
      source: { file: 'oddr.v', line: 124 } };
    const clock = 'ssio_ddr_out.data_oddr_inst.clk';
    expect(nodes).toHaveLength(2);
    expect(nodes).toEqual(expect.arrayContaining([
      expect.objectContaining({ ...state, source: expect.objectContaining(state.source), sensitivity: [{ path: clock, edge: 'PosEdge' }] }),
      expect.objectContaining({ ...state, source: expect.objectContaining(state.source), sensitivity: [{ path: clock, edge: 'NegEdge' }] }),
    ]));
  });

  withEngines('finds the two register boundaries feeding the output without leaking inputs from earlier cycles', async () => {
    const result = await traceRtl(root, { mode: 'fanin', signal: 'ssio_ddr_out.output_q' });
    expect(result.nodes.map(n => n.path)).toEqual([
      'ssio_ddr_out.data_oddr_inst.q',
      'ssio_ddr_out.data_oddr_inst.genblk1.q_reg',
      'ssio_ddr_out.data_oddr_inst.genblk1.q_reg',
    ]);
    expect(result.nodes.filter(n => n.kind === 'State').map(n => n.sensitivity?.[0].edge).sort())
      .toEqual(['NegEdge', 'PosEdge']);
  });

  withEngines('reports the loads of DDR input 2 up to its first sampling register', async () => {
    const result = await traceRtl(root, { mode: 'fanout', signal: 'ssio_ddr_out.input_d2' });
    expect(result.nodes).toMatchObject([
      { path: 'ssio_ddr_out.data_oddr_inst.d2', kind: 'Port' },
      { path: 'ssio_ddr_out.data_oddr_inst.genblk1.d_reg_2', kind: 'State',
        sensitivity: [{ path: 'ssio_ddr_out.data_oddr_inst.clk', edge: 'PosEdge' }] },
    ]);
  });

  withEngines('shows a cross-register witness only when explicitly requested', async () => {
    const path = { mode: 'path', signal: 'ssio_ddr_out.input_d2', to: 'ssio_ddr_out.output_q' } as const;
    expect(await traceRtl(root, path)).toMatchObject({ status: 'no-modeled-path', nodes: [] });
    const result = await traceRtl(root, { ...path, throughRegisters: true });
    expect(result.status).toBe('ok');
    expect(result.nodes.map(n => n.path).filter(Boolean)).toEqual([
      path.signal, 'ssio_ddr_out.data_oddr_inst.d2',
      'ssio_ddr_out.data_oddr_inst.genblk1.d_reg_2',
      'ssio_ddr_out.data_oddr_inst.genblk1.q_reg',
      'ssio_ddr_out.data_oddr_inst.q', path.to,
    ]);
    expect(result.nodes.filter(n => n.kind === 'State').map(n => n.sensitivity?.[0].edge))
      .toEqual(['PosEdge', 'NegEdge']);
    expect(await traceRtl(root, { ...path, to: 'ssio_ddr_out.output_clk', throughRegisters: true }))
      .toMatchObject({ status: 'no-modeled-path', nodes: [] });
  });

  withEngines('rejects the wrong source lane even if both bits share a netlist node', async () => {
    useXgmii();
    const path = { mode: 'path', signal: 'xgmii_interleave.input_xgmii_c[0]',
      to: 'xgmii_interleave.output_xgmii_dc[8]' } as const;
    expect((await traceRtl(root, path)).nodes.filter(n => n.path)).toMatchObject([
      { path: 'xgmii_interleave.input_xgmii_c', range: [0, 0] },
      { path: 'xgmii_interleave.output_xgmii_dc', range: [8, 8] },
    ]);
    expect(await traceRtl(root, { ...path, signal: 'xgmii_interleave.input_xgmii_c[1]' }))
      .toMatchObject({ status: 'no-modeled-path', nodes: [] });
  });

  withEngines('never guesses between repeated leaf names and reports missing signals cleanly', async () => {
    await expect(traceRtl(root, { mode: 'fanin', signal: 'd1' }))
      .rejects.toThrow(/ambiguous.*clk_oddr_inst\.d1.*data_oddr_inst\.d1/i);
    await expect(traceRtl(root, { mode: 'drivers', signal: 'ssio_ddr_out.bad' }))
      .rejects.toThrow(/^Unknown signal.*ssio_ddr_out\.bad/);
    const viaLeaf = await traceRtl(root, { mode: 'drivers', signal: 'output_q' });
    expect(viaLeaf.nodes).toMatchObject([{ path: 'ssio_ddr_out.data_oddr_inst.q' }]);
  });

  withEngines('reports effective generate instances and their parameter-dependent widths, not unused branches', async () => {
    useFcs();
    const result = await traceRtl(root, { mode: 'list', signal: 'eth_crc_inst.data_in' });
    expect(result.nodes).toMatchObject([
      { path: 'axis_eth_fcs.crc[0].eth_crc_inst.data_in', range: [7, 0], unit: 'lfsr' },
      { path: 'axis_eth_fcs.crc[1].eth_crc_inst.data_in', range: [15, 0], unit: 'lfsr' },
    ]);
    const narrow = await traceRtl(root, { mode: 'drivers', signal: 'crc[0].eth_crc_inst.data_in[3]' });
    expect(narrow.nodes).toMatchObject([{ path: 'axis_eth_fcs.s_axis_tdata', range: [3, 3] }]);
  });

  withEngines('traces a SystemVerilog internal wire that the netlist folds into an assignment', async () => {
    const file = '9.2.2.4--always_ff.sv';
    copyFileSync(join(fixtures, 'sv-tests', file), join(root, file));
    configure({ top: 'always_tb', files: [file] });
    const result = await traceRtl(root, { mode: 'drivers', signal: 'always_tb.b' });
    expect(result.nodes).toMatchObject([{ kind: 'Constant', value: "1'b0" }]);
    const fanout = await traceRtl(root, { mode: 'fanout', signal: 'always_tb.b' });
    expect(fanout.nodes).toMatchObject([
      { kind: 'State', path: 'always_tb.q', sensitivity: [{ path: 'always_tb.a', edge: 'PosEdge' }] },
    ]);
    const data = await traceRtl(root, { mode: 'drivers', signal: 'always_tb.q' });
    expect(data.nodes).toMatchObject([{ path: 'always_tb.b' }]);
    expect(data.nodes.map(n => n.path)).not.toContain('always_tb.a');
  });

  withEngines('separates data from event controls and labels unresolved mux inputs as candidates', async () => {
    const sample = await traceRtl(root, { mode: 'drivers', signal: 'data_oddr_inst.genblk1.d_reg_2' });
    expect(sample.nodes).toMatchObject([{ path: 'ssio_ddr_out.data_oddr_inst.d2' }]);
    const mux = await traceRtl(root, { mode: 'drivers', signal: 'ssio_ddr_out.ref_clk' });
    expect(mux.nodes.map(n => n.path).sort()).toEqual(['ssio_ddr_out.clk', 'ssio_ddr_out.clk90']);
    expect(mux.precision).toBe('conservative');
  });

  withEngines('loads headers from explicit include directories and honors the selected macro branch', async () => {
    const file = '22.4--include_via_define.sv';
    mkdirSync(join(root, 'include'));
    copyFileSync(join(fixtures, 'sv-tests', file), join(root, file));
    copyFileSync(join(fixtures, 'sv-tests/dummy_include.sv'), join(root, 'include/dummy_include.sv'));
    const config = { top: 'top', files: [file], includeDirs: ['include'] };
    configure(config);
    expect((await traceRtl(root, { mode: 'list', signal: '' })).nodes).toEqual([]);
    configure({ ...config, defines: { NEVER: 1 } });
    await expect(traceRtl(root, { mode: 'list', signal: '' }))
      .rejects.toThrow(/SHOULD_NOT_BE_INCLUDED/);
  });

  withEngines('uses the selected language standard for parsing and elaboration', async () => {
    const file = '9.2.2.4--always_ff.sv';
    copyFileSync(join(fixtures, 'sv-tests', file), join(root, file));
    const design = { top: 'always_tb', files: [file] };
    configure({ ...design, standard: '1364-2005' });
    await expect(traceRtl(root, { mode: 'list', signal: '' })).rejects.toThrow(/always_ff\.sv:19:/);
    for (const standard of ['1800-2017', '1800-2023']) {
      configure({ ...design, standard });
      const result = await traceRtl(root, { mode: 'drivers', signal: 'always_tb.b' });
      expect(result).toMatchObject({ top: 'always_tb', standard, nodes: [{ value: "1'b0" }] });
    }
  });

  withEngines('rejects misspelled build settings instead of silently tracing the default design', async () => {
    for (const [override, message] of [
      [{ parameters: { WIDHT: 8 } }, /Unknown.*parameter.*WIDHT/],
      [{ define: { NEVER: 1 } }, /Unknown.*setting.*define/],
      [{ files: [] }, /files.*non-empty/],
      [{ top: 'bad top' }, /top.*identifier/],
      [{ standard: '2009' }, /Unsupported.*standard/],
      [{ files: ['missing.sv'] }, /Missing.*missing.sv/],
      [{ files: [...ddr.files, 'oddr.v'] }, /Duplicate.*oddr.v/],
      [{ parameters: { WIDTH: [] } }, /WIDTH.*integer.*string/],
    ] as const) {
      configure({ ...ddr, ...override });
      await expect(traceRtl(root, { mode: 'list', signal: '' })).rejects.toThrow(message);
    }
  });

  withEngines('rejects external file, include, and symlink targets under the project policy', async () => {
    mkdirSync(join(root, 'design'));
    const nested = join(root, 'design');
    const list = (files: string[], includeDirs: string[] = []) => {
      writeFileSync(join(nested, 'spannercg.rtl.json'), JSON.stringify({ top: 'oddr', files, includeDirs }));
      return traceRtl(nested, { mode: 'list', signal: '' });
    };
    await expect(list(['../oddr.v'])).rejects.toThrow(/outside the project/);
    copyFileSync(join(root, 'oddr.v'), join(nested, 'oddr.v'));
    await expect(list(['oddr.v'], ['..'])).rejects.toThrow(/outside the project/);
    symlinkSync(join(root, 'oddr.v'), join(nested, 'external.v'));
    await expect(list(['external.v'])).rejects.toThrow(/outside the project/);
    const include = '22.4--include_basic.sv';
    copyFileSync(join(fixtures, 'sv-tests', include), join(nested, include));
    symlinkSync(join(root, 'oddr.v'), join(nested, 'dummy_include.sv'));
    await expect(list([include])).rejects.toThrow(/outside the project/);
  });

  withEngines('fails clearly for invalid top names, invalid JSON and a missing design file', async () => {
    const list = () => traceRtl(root, { mode: 'list', signal: '' });
    configure({ ...ddr, top: 'absent' });
    await expect(list()).rejects.toThrow(/absent.*not a valid top/i);
    const file = join(root, 'spannercg.rtl.json');
    writeFileSync(file, '{');
    await expect(list()).rejects.toThrow(/spannercg\.rtl\.json.*line 1/);
    rmSync(file);
    await expect(list()).rejects.toThrow(/^Missing spannercg\.rtl\.json/);
  });

  function cli(...args: string[]) {
    return spawnSync(process.execPath, [join(__dirname, '../dist/bin/codegraph.js'), 'rtl', ...args, '-p', root], {
      encoding: 'utf8', timeout: 15_000,
      env: { ...process.env, SPANNERCG_NO_DAEMON: '1', SPANNERCG_WASM_RELAUNCHED: '1' },
    });
  }

  withEngines('runs the local trace command without indexing or a database and emits machine-readable results', () => {
    const result = cli('path', 'input_d1', '--to', 'output_q', '--through-registers', '--json');
    expect(result.status, result.stderr).toBe(0);
    const trace = JSON.parse(result.stdout);
    expect(trace).toMatchObject({ status: 'ok', top: 'ssio_ddr_out', standard: '1800-2023' });
    expect(trace.nodes.at(-1)).toMatchObject({ path: 'ssio_ddr_out.output_q' });
    expect(trace.nodes.find((n: { kind: string }) => n.kind === 'State').sensitivity)
      .toEqual([{ path: 'ssio_ddr_out.data_oddr_inst.clk', edge: 'PosEdge' }]);
  });

  it('rejects ill-formed queries with one JSON error before launching Python', () => {
    for (const [args, message] of [
      [['bad', 'output_q'], /mode/],
      [['drivers'], /signal/],
      [['path', 'input_d1'], /--to/],
      [['drivers', 'output_q', '--through-registers'], /only.*path/],
      [['fanin', 'output_q', '--to', 'input_d1'], /only.*path/],
    ] as const) {
      const result = cli(...args, '--json');
      expect(result.status).toBe(1);
      expect(JSON.parse(result.stdout).error).toMatch(message);
      expect(result.stderr).not.toMatch(/Traceback|\bat \S+ \(|\.py:/);
    }
  });

  withEngines('passes signal names as data, including shell punctuation', () => {
    const response = cli('drivers', '$(echo hi)', '--json');
    expect(response.status).toBe(1);
    expect(JSON.parse(response.stdout).error).toMatch(/Unknown signal.*\$\(echo hi\)/);
  });

  withEngines('prints a readable route with clock edges, source lines, and honest negative results', () => {
    const route = cli('path', 'input_d2', '--to', 'output_q', '--through-registers');
    expect(route.stdout).toContain('ssio_ddr_out (1800-2023)');
    expect(route.stdout).toMatch(/d_reg_2.*oddr\.v:122.*PosEdge.*data_oddr_inst\.clk/);
    expect(route.stdout).toMatch(/q_reg.*oddr\.v:124.*NegEdge.*data_oddr_inst\.clk/);
    expect(cli('path', 'input_d2', '--to', 'output_q').stdout).toMatch(/No modeled.*path.*register/i);
    expect(cli('drivers', 'ref_clk').stdout).toMatch(/conservative/i);
    expect(cli('drivers', 'clk_oddr_inst.d1').stdout).toContain("1'b1");
  });

  withEngines('points to the assignment writing a selected bit, distinct from its port declaration', async () => {
    useXgmii();
    const control = await traceRtl(root, { mode: 'drivers', signal: 'output_xgmii_dc[8]' });
    expect(control.writes).toMatchObject([{ file: 'xgmii_interleave.v', line: 43, column: 8 }]);
    const span = await traceRtl(root, { mode: 'drivers', signal: 'output_xgmii_dc[9:7]' });
    expect(span.writes?.map(w => w.line)).toEqual([42, 43, 44]);
    expect(cli('drivers', 'output_xgmii_dc[8]').stdout).toContain('xgmii_interleave.v:43:8');
  });

  withEngines('keeps simple XGMII wiring ranges precise in both directions', async () => {
    useXgmii();
    const load = await traceRtl(root, { mode: 'fanout', signal: 'input_xgmii_c[1]' });
    expect(load.nodes).toMatchObject([{ path: 'xgmii_interleave.output_xgmii_dc', range: [17, 17] }]);
    const data = await traceRtl(root, { mode: 'fanin', signal: 'output_xgmii_dc[12:9]' });
    expect(data.nodes).toMatchObject([{ path: 'xgmii_interleave.input_xgmii_d', range: [11, 8] }]);
  });

  withEngines('discovers internal registers and wires without duplicating ports or listing inactive branches', async () => {
    const result = await traceRtl(root, { mode: 'list', signal: '' });
    const paths = result.nodes.map(n => n.path);
    expect(paths.length).toBe(new Set(paths).size);
    expect(paths).toContain('ssio_ddr_out.data_oddr_inst.genblk1.q_reg');
    expect(paths).toContain('ssio_ddr_out.ref_clk');
    expect(paths.some(p => p?.includes('altddio_out'))).toBe(false);
    expect(result.nodes.find(n => n.path === 'ssio_ddr_out.input_d1')).toMatchObject({
      kind: 'Port', direction: 'input', unit: 'ssio_ddr_out',
    });
    expect(result.nodes.find(n => n.path === 'ssio_ddr_out.ref_clk')).toMatchObject({
      kind: 'Net', source: { file: 'ssio_ddr_out.v', line: 58 },
    });
  });

  it('offers an actionable dependency error without executing a project-supplied interpreter', async () => {
    try {
      vi.stubEnv('SPANNERCG_RTL_PYTHON', './python');
      await expect(traceRtl(root, { mode: 'list', signal: '' })).rejects.toThrow(/absolute path.*Python/);
      vi.stubEnv('SPANNERCG_RTL_PYTHON', join(root, 'no-python'));
      await expect(traceRtl(root, { mode: 'list', signal: '' }))
        .rejects.toThrow(/Python 3\.11.*SPANNERCG_RTL_PYTHON/);
    } finally {
      vi.unstubAllEnvs();
    }
  });

  it('ships the worker and the pinned engine pair in the npm package', () => {
    const packed = spawnSync('npm', ['pack', '--ignore-scripts', '--dry-run', '--offline', '--json'], {
      cwd: join(__dirname, '..'), encoding: 'utf8', maxBuffer: 4 * 1024 * 1024,
    });
    expect(packed.status, packed.stderr).toBe(0);
    const names = JSON.parse(packed.stdout)[0].files.map((f: { path: string }) => f.path);
    expect(names).toContain('assets/rtl/trace.py');
    expect(names).toContain('assets/rtl/requirements.txt');
  }, 90_000);

  withEngines('explains how to install the optional engines on a clean interpreter', async () => {
    const environment = join(root, 'empty-env');
    const created = spawnSync(process.env.SPANNERCG_RTL_PYTHON!, ['-I', '-m', 'venv', '--without-pip', environment]);
    expect(created.status).toBe(0);
    const interpreter = join(environment, process.platform === 'win32' ? 'Scripts/python.exe' : 'bin/python');
    try {
      vi.stubEnv('SPANNERCG_RTL_PYTHON', interpreter);
      await expect(traceRtl(root, { mode: 'drivers', signal: 'output_q' }))
        .rejects.toThrow(/^Install.*pyslang.*pyslang-netlist.*requirements\.txt/);
    } finally {
      vi.unstubAllEnvs();
    }
  });

  withEngines('handles folded aliases as both path endpoints and never drops an intermediate clock line', async () => {
    const query = { mode: 'path', signal: 'clk90', to: 'ref_clk' } as const;
    const toWire = await traceRtl(root, query);
    expect(toWire.nodes.at(-1)).toMatchObject({ path: 'ssio_ddr_out.ref_clk' });
    const fromWire = await traceRtl(root, { ...query, signal: 'ref_clk', to: 'clk_oddr_inst.clk' });
    expect(fromWire.nodes[0]).toMatchObject({ path: 'ssio_ddr_out.ref_clk' });
    const cone = await traceRtl(root, { mode: 'fanin', signal: 'clk_oddr_inst.clk' });
    expect(cone.nodes.map(n => n.path)).toContain('ssio_ddr_out.ref_clk');
    expect(cone.precision).toBe('conservative');
  });

  withEngines('pages large result sets explicitly and never returns a partial path as a complete one', () => {
    const page = cli('list', 'oddr_inst.d1', '--limit', '1', '--json');
    expect(JSON.parse(page.stdout)).toMatchObject({
      total: 2, offset: 0, truncated: true, nodes: [{ path: 'ssio_ddr_out.clk_oddr_inst.d1' }],
    });
    const next = cli('list', 'oddr_inst.d1', '--offset', '1', '--limit', '1', '--json');
    expect(JSON.parse(next.stdout)).toMatchObject({
      total: 2, offset: 1, truncated: false, nodes: [{ path: 'ssio_ddr_out.data_oddr_inst.d1' }],
    });
    expect(cli('list', '--limit', '0').status).toBe(1);
    expect(cli('path', 'input_d1', '--to', 'data_oddr_inst.d1', '--limit', '1').status).toBe(1);
  });

  function useSynchronizer() {
    const files = ['prim_flop_2sync.sv', 'prim_flop.sv'];
    for (const file of files) copyFileSync(join(fixtures, 'ibex', file), join(root, file));
    configure({ top: 'prim_flop_2sync', files, parameters: { Width: 8 } });
  }

  withEngines('keeps the synchronizer output port and its state distinct, including asynchronous reset', async () => {
    useSynchronizer();
    const top = 'prim_flop_2sync';
    const route = await traceRtl(root, { mode: 'path', signal: top + '.d_i', to: top + '.q_o', throughRegisters: true });
    const states = route.nodes.filter(n => n.kind === 'State');
    expect(states.map(n => n.path)).toEqual([top + '.u_sync_1.q_o', top + '.u_sync_2.q_o']);
    const stage = await traceRtl(root, { mode: 'drivers', signal: 'u_sync_2.q_o' });
    expect(stage.nodes).toHaveLength(1);
    expect(stage.nodes[0]).toMatchObject({ kind: 'State', path: top + '.u_sync_2.q_o', range: [7, 0] });
    expect(stage.nodes[0].sensitivity).toEqual(expect.arrayContaining([
      { path: top + '.u_sync_2.clk_i', edge: 'PosEdge' },
      { path: top + '.u_sync_2.rst_ni', edge: 'NegEdge' },
    ]));
  });

  withEngines('preserves the wire between two instances even when a port represents that wire in the netlist', async () => {
    useSynchronizer();
    const signal = 'prim_flop_2sync.intq';
    expect((await traceRtl(root, { mode: 'drivers', signal })).nodes).toMatchObject([
      { path: 'prim_flop_2sync.u_sync_1.q_o', kind: 'Port' },
    ]);
    const dst = 'prim_flop_2sync.u_sync_2.d_i';
    const path = await traceRtl(root, { mode: 'path', signal, to: dst });
    expect(path.nodes.map(n => n.path)).toEqual([signal, dst]);
    const reversed = await traceRtl(root, { mode: 'path', signal: dst, to: signal });
    expect(reversed.status).toBe('no-modeled-path');
  });

  withEngines('checks sliced module connections in both directions before reporting a path', async () => {
    useFcs();
    const to = 'crc[0].eth_crc_inst.data_in[3]';
    const path = { mode: 'path', signal: 's_axis_tdata[3]', to } as const;
    expect(await traceRtl(root, { ...path, signal: 's_axis_tdata[11]' }))
      .toMatchObject({ status: 'no-modeled-path', nodes: [] });
    expect(await traceRtl(root, path)).toMatchObject({ status: 'ok', precision: 'conservative' });
    expect((await traceRtl(root, { mode: 'fanin', signal: to })).nodes)
      .toMatchObject([{ path: 'axis_eth_fcs.s_axis_tdata', range: [3, 3] }]);
    const loads = await traceRtl(root, { mode: 'fanout', signal: 's_axis_tdata[11]' });
    expect(loads.nodes.filter(n => n.path?.endsWith('.data_in')))
      .toMatchObject([{ path: 'axis_eth_fcs.crc[1].eth_crc_inst.data_in', range: [11, 11] }]);
  });

  withEngines('does not treat a memory word as a packed bit or invent a driver for an unpacked array', async () => {
    useFcs();
    await expect(traceRtl(root, { mode: 'drivers', signal: 'crc_next[1]' }))
      .rejects.toThrow(/unpacked array.*crc_next/i);
  });

  withEngines('locates both the reset and data writes in each instance of the same flop', async () => {
    useSynchronizer();
    for (const stage of [1, 2]) {
      const result = await traceRtl(root, { mode: 'drivers', signal: 'u_sync_' + stage + '.q_o[2]' });
      expect(result.writes).toEqual([
        { file: 'prim_flop.sv', line: 17, column: 7 },
        { file: 'prim_flop.sv', line: 19, column: 7 },
      ]);
    }
  });

  withEngines('tracks one bit through two flops, including the connecting wire, and rejects a different lane', async () => {
    useSynchronizer();
    const query = { mode: 'path', signal: 'prim_flop_2sync.d_i[2]',
      to: 'prim_flop_2sync.q_o[2]', throughRegisters: true } as const;
    const route = await traceRtl(root, query);
    expect(route.nodes.map(n => n.path)).toContain('prim_flop_2sync.intq');
    expect(route.nodes.filter(n => n.kind === 'State').map(n => n.range)).toEqual([[2, 2], [2, 2]]);
    expect(await traceRtl(root, { ...query, to: 'prim_flop_2sync.q_o[5]' }))
      .toMatchObject({ status: 'no-modeled-path', nodes: [] });
  });

  withEngines('reports the active engine versions and compiler warnings along with usable results', async () => {
    const result = await traceRtl(root, { mode: 'drivers', signal: 'output_q' });
    expect(result).toMatchObject({
      engines: { pyslang: '12.2.0', 'pyslang-netlist': '0.14.0' },
      warnings: expect.arrayContaining([
        expect.objectContaining({ message: expect.stringMatching(/unnamed/i), source: expect.objectContaining({ file: 'oddr.v' }) }),
      ]),
    });
    expect(cli('list', 'output_q').stdout).toMatch(/warning.*oddr\.v:.*unnamed/i);
  });

  withEngines('narrows selected output drivers across the instance boundary and its state', async () => {
    useSynchronizer();
    const port = await traceRtl(root, { mode: 'drivers', signal: 'prim_flop_2sync.q_o[5:3]' });
    expect(port.nodes).toMatchObject([{ path: 'prim_flop_2sync.u_sync_2.q_o', range: [5, 3] }]);
    const storage = await traceRtl(root, { mode: 'drivers', signal: 'u_sync_2.q_o[4]' });
    expect(storage.nodes).toMatchObject([{ kind: 'State', range: [4, 4] }]);
    const source = await traceRtl(root, { mode: 'fanin', signal: 'prim_flop_2sync.q_o[5]' });
    expect(source.nodes).toMatchObject([
      { kind: 'Port', range: [5, 5] }, { kind: 'State', range: [5, 5] },
    ]);
  });

  it('does not print the worker command, project paths, or traceback on interpreter failure', async () => {
    try {
      vi.stubEnv('SPANNERCG_RTL_PYTHON', process.execPath);
      const result = cli('drivers', 'output_q', '--json');
      expect(result.status).toBe(1);
      expect(JSON.parse(result.stdout).error).toMatch(/^RTL worker failed.*SPANNERCG_RTL_PYTHON/);
      expect(result.stdout).not.toContain(process.execPath);
      expect(result.stdout).not.toContain(root);
      expect(result.stdout).not.toContain('trace.py');
    } finally {
      vi.unstubAllEnvs();
    }
  });

  withEngines('runs the checked-in Verilog-2005 example with an explicit top, file list, and width', async () => {
    const result = await traceRtl(fixtures, { mode: 'drivers', signal: 'data_oddr_inst.d1[6]' });
    expect(result).toMatchObject({
      standard: '1364-2005', top: 'ssio_ddr_out',
      nodes: [{ path: 'ssio_ddr_out.input_d1', range: [6, 6] }],
    });
  });

  it.runIf(process.env.SPANNERCG_RTL_BUNDLE && process.env.SPANNERCG_RTL_PYTHON)('traces with the standalone release bundle', () => {
    const result = spawnSync(process.env.SPANNERCG_RTL_BUNDLE!, ['rtl', 'drivers', 'data_oddr_inst.d1[6]',
      '-p', fixtures, '--json'], { encoding: 'utf8', timeout: 30_000 });
    expect(result.status, result.stderr + result.stdout).toBe(0);
    expect(JSON.parse(result.stdout).nodes).toMatchObject([{ path: 'ssio_ddr_out.input_d1', range: [6, 6] }]);
  }, 35_000);

  withEngines('recovers an output-to-wire connection folded into one native node in the correct direction', async () => {
    useSynchronizer();
    const query = { mode: 'path', signal: 'u_sync_1.q_o[3]', to: 'intq[3]' } as const;
    expect((await traceRtl(root, query)).nodes).toMatchObject([
      { path: 'prim_flop_2sync.u_sync_1.q_o', kind: 'Port', range: [3, 3] },
      { path: 'prim_flop_2sync.intq', kind: 'Variable', range: [3, 3] },
    ]);
    expect((await traceRtl(root, { ...query, to: 'intq[4]' })).status).toBe('no-modeled-path');
    expect((await traceRtl(root, { ...query, signal: query.to, to: query.signal })).status).toBe('no-modeled-path');
  });

  function useGmii() {
    const files = ['gmii_phy_if.v', 'ssio_sdr_in.v', 'ssio_sdr_out.v', 'oddr.v'];
    for (const file of files) copyFileSync(join(fixtures, file), join(root, file));
    configure({ top: 'gmii_phy_if', files });
  }

  withEngines('maps concatenated GMII port lanes across controls and an output register', async () => {
    useGmii();
    const reg = 'tx_ssio_sdr_inst.output_q_reg';
    const query = { mode: 'path', to: 'phy_gmii_txd[2]' } as const;
    expect(await traceRtl(root, { ...query, signal: reg + '[2]' }))
      .toMatchObject({ status: 'no-modeled-path', nodes: [] });
    const path = await traceRtl(root, { ...query, signal: reg + '[4]' });
    expect(path.nodes.filter(n => n.path).map(n => n.range)).toEqual([[4, 4], [4, 4], [2, 2]]);
    const port = 'tx_ssio_sdr_inst.input_d';
    for (const [bit, input, index] of [[0, '_er', 0], [1, '_en', 0], [4, 'd', 2]] as const) {
      const result = await traceRtl(root, { mode: 'drivers', signal: port + '[' + bit + ']' });
      expect(result.nodes).toMatchObject([{ path: 'gmii_phy_if.mac_gmii_tx' + input, range: [index, index] }]);
    }
  });

  withEngines('keeps DDR lane identity up to the state boundary without repeating data drivers', async () => {
    configure({ ...ddr, parameters: { WIDTH: 8 } });
    const prefix = 'ssio_ddr_out.data_oddr_inst.';
    const { nodes } = await traceRtl(root, { mode: 'drivers', signal: prefix + 'genblk1.q_reg[2]' });
    expect(nodes).toHaveLength(2);
    expect(nodes).toEqual(expect.arrayContaining([
      expect.objectContaining({ path: prefix + 'd1', range: [2, 2] }),
      expect.objectContaining({ path: prefix + 'genblk1.d_reg_2', range: [2, 2] }),
    ]));
    const loads = await traceRtl(root, { mode: 'fanout', signal: 'input_d2[2]' });
    expect(loads.nodes).toMatchObject([
      { path: prefix + 'd2', range: [2, 2] },
      { path: prefix + 'genblk1.d_reg_2', kind: 'State', range: [2, 2] },
    ]);
  });

  withEngines('shows the folded intermediate wire on queries from either side of a port connection', async () => {
    useSynchronizer();
    const input = 'u_sync_2.d_i[3]';
    const output = 'u_sync_1.q_o[3]';
    const wire = { path: 'prim_flop_2sync.intq', kind: 'Variable', range: [3, 3] };
    expect((await traceRtl(root, { mode: 'drivers', signal: input })).nodes).toMatchObject([wire]);
    for (const query of [{ mode: 'fanin', signal: input }, { mode: 'fanout', signal: output }] as const) {
      const result = await traceRtl(root, query);
      expect(result.nodes.filter(n => n.path === wire.path)).toMatchObject([wire]);
    }
  });
});
