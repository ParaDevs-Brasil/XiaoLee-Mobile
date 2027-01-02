/**
 * Only for the node tests: resolves `./file` and `../file` with `.ts`, as Metro and TypeScript do.
 * The tests import this first and load the modules with `await import(...)`.
 */
// @ts-ignore the app does not include node types
import { registerHooks } from 'node:module';

registerHooks({
  resolve(specifier: string, context: unknown, next: (s: string, c: unknown) => unknown) {
    return next(/^\.{1,2}\/[\w-]+$/.test(specifier) ? `${specifier}.ts` : specifier, context);
  },
});
