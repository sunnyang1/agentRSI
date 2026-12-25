const ts = require('typescript');
const path = require('node:path');

function analyze(root) {
  const config = ts.readConfigFile(path.join(root, 'tsconfig.json'), ts.sys.readFile);
  if (config.error) throw new Error(config.error.messageText);
  const { options } = ts.parseJsonConfigFileContent(config.config, ts.sys, root);
  const files = ts.sys.readDirectory(path.join(root, 'src'), ['.ts', '.tsx', '.mts', '.cts']);
  const graph = new Map();
  const errors = [];
  const key = (file) => path.relative(root, file).replaceAll('\\', '/');
  const thread = (name) => name.match(/_(main|render|worker)_thread\.[cm]?tsx?$/)?.[1];

  for (const file of files) {
    const name = key(file);
    const source = ts.createSourceFile(file, ts.sys.readFile(file), ts.ScriptTarget.Latest, true);
    const dependencies = new Set();
    graph.set(name, dependencies);

    function visit(node) {
      let target;
      if (ts.isImportDeclaration(node) || ts.isExportDeclaration(node)) {
        target = node.moduleSpecifier;
      } else if (ts.isCallExpression(node) &&
          (node.expression.kind === ts.SyntaxKind.ImportKeyword || node.expression.getText() === 'require')) {
        target = node.arguments[0];
        if (!target || !ts.isStringLiteralLike(target)) errors.push(name + ': unresolved dynamic import');
      } else if (ts.isExternalModuleReference(node)) {
        target = node.expression;
      }
      if (target && ts.isStringLiteralLike(target)) {
        const specifier = target.text;
        const resolved = ts.resolveModuleName(specifier, file, options, ts.sys).resolvedModule;
        if (resolved && !resolved.isExternalLibraryImport) {
          dependencies.add(key(resolved.resolvedFileName));
        } else if (!resolved && /^(?:\.|@\/)/.test(specifier) && !specifier.endsWith('.css')) {
          errors.push(name + ': unresolved ' + specifier);
        }
      }
      if (ts.isIdentifier(node) && ['window', 'document', 'localStorage', 'sessionStorage'].includes(node.text)
          && thread(name) !== 'main' && name !== 'src/test-setup.ts') {
        errors.push(name + ': browser access requires _main_thread');
      }
      ts.forEachChild(node, visit);
    }
    visit(source);
  }
  for (const name of graph.keys()) {
    const role = thread(name);
    if (!role) continue;
    const seen = new Set([name]);
    const routes = [[name]];
    for (const route of routes) {
      for (const dependency of graph.get(route.at(-1)) ?? []) {
        if (seen.has(dependency)) continue;
        seen.add(dependency);
        const next = [...route, dependency];
        if (thread(dependency) && thread(dependency) !== role) {
          errors.push('thread boundary: ' + next.join(' -> '));
        } else {
          routes.push(next);
        }
      }
    }
  }
  return [...new Set(errors)];
}

module.exports = analyze;
if (require.main === module) {
  const errors = analyze(path.resolve(__dirname, '..'));
  for (const error of errors) console.error(error);
  if (errors.length) process.exitCode = 1;
}
