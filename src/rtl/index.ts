// SPDX-License-Identifier: MIT

import { execFile } from 'node:child_process';
import { isAbsolute, resolve } from 'node:path';
import { promisify } from 'node:util';

export interface RtlQuery {
  mode: 'drivers' | 'list' | 'fanin' | 'fanout' | 'path';
  to?: string;
  throughRegisters?: boolean;
  signal: string;
  limit?: number;
  offset?: number;
}

interface RtlLocation { file: string; line: number; column: number }

export interface RtlNode {
  kind: string;
  path?: string;
  value?: string;
  direction?: string;
  unit?: string;
  range?: [number, number];
  sensitivity?: { path: string | null; edge: string }[];
  source?: RtlLocation;
}

export interface RtlResult {
  nodes: RtlNode[];
  writes?: RtlLocation[];
  total: number;
  offset: number;
  truncated: boolean;
  top: string;
  standard: string;
  engines: { pyslang: string; 'pyslang-netlist': string };
  warningCount: number;
  warnings: { message: string; source: RtlLocation | null }[];
  precision?: 'conservative';
  status?: 'ok' | 'no-modeled-driver' | 'no-modeled-path';
}

/** Format one local RTL query. Only a path is ordered by dependency. */
export function formatRtl(result: RtlResult, query: RtlQuery): string {
  const lines = [`${result.top} (${result.standard})  ${query.mode} ${query.signal}${query.to ? ' -> ' + query.to : ''}`];
  for (const { message, source } of result.warnings) {
    const where = source ? `${source.file}:${source.line}:${source.column} ` : '';
    lines.push(`Warning  ${where}${message}`);
  }
  if (result.warningCount > result.warnings.length) {
    lines.push(`${result.warningCount - result.warnings.length} further compiler warnings omitted.`);
  }
  if (result.status === 'no-modeled-path') {
    lines.push(query.throughRegisters ? 'No modeled path found.' : 'No modeled path without crossing registers.');
  } else if (result.status === 'no-modeled-driver') {
    lines.push('No modeled driver found.');
  } else if (!result.nodes.length) {
    lines.push('No matches.');
  }
  if (result.precision === 'conservative') lines.push('Conservative dependencies. May include inactive inputs.');
  for (const loc of result.writes ?? []) lines.push(`  Write at ${loc.file}:${loc.line}:${loc.column}`);
  for (const node of result.nodes) {
    const bits = node.range ? '[' + [...new Set(node.range)].join(':') + ']' : '';
    const loc = node.source;
    const where = loc ? `  ${loc.file}:${loc.line}:${loc.column}` : '';
    const events = (node.sensitivity ?? []).map(e => `  ${e.edge} ${e.path ?? '(expression)'}`).join('');
    const prefix = query.mode === 'path' ? ' -> ' : '    ';
    lines.push(`${prefix}${node.kind} ${node.path ?? node.value ?? ''}${bits}${where}${events}`.trimEnd());
  }
  if (result.truncated) {
    lines.push(`More results available (${result.total} total). Use --offset ${result.offset + result.nodes.length}.`);
  }
  return lines.join('\n');
}

/** Trace one explicitly configured, local design in an isolated Python process. */
export async function traceRtl(root: string, query: RtlQuery): Promise<RtlResult> {
  if (!['list', 'drivers', 'fanin', 'fanout', 'path'].includes(query.mode)) {
    throw new Error('Expected an RTL mode of list, drivers, fanin, fanout or path');
  }
  if (query.mode !== 'list' && !query.signal?.trim()) throw new Error('A signal is required');
  if (query.mode === 'path') {
    if (!query.to?.trim()) throw new Error('A path requires --to <signal>');
  } else if (query.to !== undefined || query.throughRegisters) {
    throw new Error('--to and --through-registers are only valid for path');
  }
  if (query.mode === 'path' && (query.limit !== undefined || query.offset !== undefined)) {
    throw new Error('Paths cannot be paged');
  }
  if (query.limit !== undefined && (!Number.isInteger(query.limit) || query.limit < 1 || query.limit > 1000)) {
    throw new Error('Expected a limit between 1 and 1000');
  }
  if (query.offset !== undefined && (!Number.isSafeInteger(query.offset) || query.offset < 0)) {
    throw new Error('Expected a non-negative integer offset');
  }
  const interpreter = process.env.SPANNERCG_RTL_PYTHON;
  if (!interpreter || !isAbsolute(interpreter)) {
    throw new Error('Set SPANNERCG_RTL_PYTHON to the absolute path of a Python 3.11+ virtual environment interpreter.');
  }
  const script = resolve(__dirname, '../../assets/rtl/trace.py');
  const { stdout } = await promisify(execFile)(interpreter, ['-I', '-B', script, JSON.stringify(query)], {
    cwd: root, timeout: 60_000, maxBuffer: 4 * 1024 * 1024,
  }).catch((err: NodeJS.ErrnoException & { killed?: boolean }) => {
    if (err.code === 'ENOENT' || err.code === 'EACCES') {
      throw new Error('Cannot launch Python 3.11+. Check the project directory and SPANNERCG_RTL_PYTHON.');
    }
    if (err.code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER') {
      throw new Error('RTL output exceeded 4 MiB. Narrow the query or use a smaller page.');
    }
    if (err.killed) throw new Error('RTL analysis timed out after 60 seconds.');
    throw new Error('RTL worker failed. Check SPANNERCG_RTL_PYTHON and the pinned engine versions.');
  });
  let result;
  try {
    result = JSON.parse(stdout);
  } catch {
    throw new Error('Invalid RTL worker response. Check SPANNERCG_RTL_PYTHON.');
  }
  if (result.error) throw new Error(result.error);
  return result;
}
