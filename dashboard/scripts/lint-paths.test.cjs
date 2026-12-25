const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const test = require('node:test');
const analyze = require('./lint-paths.cjs');

test('thread restrictions follow aliases, exports, cycles and dynamic imports', (t) => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'fides-lint-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  fs.mkdirSync(path.join(root, 'src'));
  const write = (file, text) => fs.writeFileSync(path.join(root, file), text);
  write('tsconfig.json', JSON.stringify({
    compilerOptions: { moduleResolution: 'bundler', baseUrl: '.', paths: { '@/*': ['src/*'] } },
  }));
  write('src/theme_main_thread.ts', 'export const mode = window.name');
  write('src/common.ts', 'export * from "@/theme_main_thread"');
  write('src/view_render_thread.tsx', 'import "./common"');
  write('src/task_worker_thread.ts', 'import("./theme_main_thread")');
  assert.equal(analyze(root).length, 2);
  assert.match(analyze(root).join('\n'), /view_render_thread.tsx -> src\/common.ts -> src\/theme_main_thread.ts/);
  write('src/common.ts', 'import "./view_render_thread"');
  write('src/task_worker_thread.ts', 'export const answer = 42');
  assert.deepEqual(analyze(root), []);
  write('src/common.ts', 'window.alert()');
  assert.match(analyze(root).join('\n'), /requires _main_thread/);
});
