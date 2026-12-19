#!/usr/bin/env node
// A stand-in for `claude -p --output-format json --json-schema <schema>` used by tools/e2e_ai.py (and CI): no
// network, no AI. It answers with an object that fits the schema; the fields "echo_schema" and "echo_prompt", when
// the schema has them, get exactly the --json-schema argument and the prompt it received, so the caller can check
// that both arrived byte for byte (Windows npm shims and cmd.exe are where they would get mangled).
const args = process.argv.slice(2);
if (args.includes('--version')) { console.log('9.9.9 (Claude Code)'); process.exit(0); }
const at = args.indexOf('--json-schema');
const raw = at >= 0 ? args[at + 1] : '{}';
let schema;
try { schema = JSON.parse(raw); } catch (e) { console.error('bad --json-schema: ' + e.message); process.exit(2); }

let input = '';
process.stdin.setEncoding('utf8');
process.stdin.on('data', c => { input += c; });
process.stdin.on('end', () => {
  const fill = s => {
    if (!s || typeof s !== 'object') return null;
    if (s.enum) return s.enum[0];
    const t = Array.isArray(s.type) ? s.type[0] : s.type;
    if (s.anyOf || s.oneOf) return fill((s.anyOf || s.oneOf)[0]);
    if (t === 'object' || s.properties) {
      const o = {};
      for (const [k, v] of Object.entries(s.properties || {})) {
        o[k] = k === 'echo_schema' ? raw : k === 'echo_prompt' ? input : fill(v);
      }
      return o;
    }
    if (t === 'array') return [];
    if (t === 'integer' || t === 'number') return 0;
    if (t === 'boolean') return false;
    return 'x';
  };
  const out = {type: 'result', subtype: 'success', is_error: false, result: '', structured_output: fill(schema),
               usage: {input_tokens: 1, output_tokens: 1}};
  process.stdout.write(JSON.stringify(out));
});
